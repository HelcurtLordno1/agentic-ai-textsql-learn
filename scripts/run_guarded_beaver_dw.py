"""Run one frozen 121-question BEAVER DW campaign through the project's A1 service."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from agentic_text2sql.adapters.llm.ollama_provider import OllamaProvider
from agentic_text2sql.adapters.mysql import MySQLClient, MySQLTarget
from agentic_text2sql.contracts.assessment import RepairContract
from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.contracts.planning import LogicalPlan
from agentic_text2sql.contracts.sql import DirectStatus
from agentic_text2sql.gpu_monitor import GpuMonitor
from agentic_text2sql.hardware import PROFILES, ProfileName, ResourceSample, unsafe_reason
from agentic_text2sql.layer2_grounding.document_builder import build_documents
from agentic_text2sql.layer2_grounding.introspector import SQLiteIntrospector
from agentic_text2sql.layer2_grounding.keyword_index import KeywordIndex
from agentic_text2sql.layer2_grounding.mysql_catalog import inspect_mysql
from agentic_text2sql.layer2_grounding.retriever import HybridRetriever
from agentic_text2sql.layer2_grounding.service import GroundingService
from agentic_text2sql.layer2_grounding.value_index import (
    CellValueIndex,
    build_mysql_value_index,
)
from agentic_text2sql.layer2_grounding.warehouse_atlas import (
    WarehouseSemanticAtlas,
    build_warehouse_atlas,
)
from agentic_text2sql.layer2_grounding.warehouse_cards import render_table_directory_cards
from agentic_text2sql.layer2_grounding.warehouse_context import WarehouseContext
from agentic_text2sql.layer2_grounding.warehouse_evidence import WarehouseEvidence
from agentic_text2sql.layer2_grounding.warehouse_grounding import WarehouseGrounder
from agentic_text2sql.layer2_grounding.warehouse_relations import (
    RelationshipProfile,
    admitted_profile,
)
from agentic_text2sql.layer3_generation.a1_prompt import (
    build_a1_prompt,
    build_evidence,
    complete_empty_relation_context,
    enforce_prompt_budget,
)
from agentic_text2sql.layer4_validation.output_clauses import (
    OutputClauseReviewer,
    explicit_output_disjunction,
)
from agentic_text2sql.layer4_validation.output_evidence import OutputEvidenceReviewer
from agentic_text2sql.layer4_validation.policy import SQLSafetyPolicy
from agentic_text2sql.layer4_validation.semantic_projection import (
    ProjectionInput,
    review_projection,
)
from agentic_text2sql.layer6_application.a1_service import A1QueryService
from agentic_text2sql.layer6_application.warehouse_service import (
    WAREHOUSE_ARMS,
    WarehouseQueryService,
    evidence_prompt,
    render_prompt,
)
from agentic_text2sql.resource_guard import guarded_process, observe_resources, workload_lease
from agentic_text2sql.settings import Settings
from agentic_text2sql.windows_monitor import WindowsHostMonitor
from agentic_text2sql_eval.runtime_checkpoint import atomic_json, atomic_text
from agentic_text2sql_eval.saved_sql_intervention import source_identity
from agentic_text2sql_eval.suite_control import boot_id, prediction_prefix
from scripts.prepare_beaver_dw import digest
from scripts.score_beaver_dw import MYSQL, PIPE, catalog_queries, mysql_instance, score
from scripts.tmux_benchmarks import OwnedServer
from scripts.tmux_experiment import ExperimentPlan, dotenv_hash, frozen_environment

ROOT = Path(__file__).resolve().parents[1]
ORIGINAL_NAME = "beaver-dw-v6-bm25-hybrid600-20261119"
RECOVERY_NAME = "beaver-dw-v6-bm25-hybrid600-sensorfix-20261120"
POWER_CPU_NAME = "beaver-dw-v6-bm25-cpu600-dw094-20261120"
POWER_HYBRID_NAME = "beaver-dw-v6-bm25-hybrid450-20261120"
EVIDENCE_TEXT_CAMPAIGN = "beaver-dw-native-evidence-r4-20261125"
AGENTIC_CAMPAIGN = "beaver-dw-native-agentic-hybrid450-r3-20261130"
AGENTIC_R4_CAMPAIGN = "beaver-dw-native-agentic-hybrid450-r4-20261130"
AGENTIC_R5_CAMPAIGN = "beaver-dw-native-agentic-hybrid450-r5-20261130"
AGENTIC_R6_CAMPAIGN = "beaver-dw-native-agentic-hybrid450-r6-20261130"
AGENTIC_R7_CAMPAIGN = "beaver-dw-native-agentic-hybrid450-r7-20261130"
AGENTIC_R8_CAMPAIGN = "beaver-dw-native-agentic-hybrid450-r8-20261201"
AGENTIC_R9_CAMPAIGN = "beaver-dw-native-agentic-hybrid450-r9-20261201"
AGENTIC_R10_CAMPAIGN = "beaver-dw-native-agentic-hybrid450-r10-20261201"
AGENTIC_R10_DIAGNOSTIC = "beaver-dw-native-agentic-hybrid450-r10-diagnostic5-20261201"
AGENTIC_R11_DIAGNOSTIC = "beaver-dw-native-agentic-hybrid450-r11-diagnostic4-20261202"
AGENTIC_R12_FULL = "beaver-dw-native-agentic-hybrid450-r12-full-20261202"
AGENTIC_R12_600 = "beaver-dw-native-agentic-hybrid600-r12-continuation-r2-20261203"
AGENTIC_R12_450_RECOVERY = "beaver-dw-native-agentic-hybrid450-r12-continuation-20261204"
AGENTIC_R12_400 = "beaver-dw-native-agentic-hybrid400-r12-continuation-20261206"
ENTERPRISE_V2_PILOT = "beaver-dw-enterprise-v2-hybrid700-g4-pilot-r2-20261209"
ENTERPRISE_V2_PAIRED = "beaver-dw-enterprise-v2-hybrid700-g4-paired-20261209"
ADJACENT_PAIRED = "beaver-dw-adjacent-schema-hybrid400-paired-r2-20261209"
ADJACENT_PAIRED_500 = "beaver-dw-adjacent-schema-hybrid500-paired-20261209"
ADJACENT_STARTUP = "beaver-dw-adjacent-hybrid500-startup-20261210"
ADJACENT_CAMPAIGNS = (ADJACENT_PAIRED, ADJACENT_PAIRED_500, ADJACENT_STARTUP)
PAIRED_CAMPAIGNS = (ENTERPRISE_V2_PAIRED, *ADJACENT_CAMPAIGNS)
ENTERPRISE_ATLAS_CAMPAIGNS = (ENTERPRISE_V2_PILOT, *PAIRED_CAMPAIGNS)
# Evaluation-only selection from R12. The worker receives the question as usual.
ENTERPRISE_COHORT = (
    "dw-119",
    "dw-052",
    "dw-116",
    "dw-087",
    "dw-039",
    "dw-101",
    "dw-080",
    "dw-031",
    "dw-060",
    "dw-050",
    "dw-044",
    "dw-114",
    "dw-025",
    "dw-065",
    "dw-026",
    "dw-108",
)
R12_CONTINUATIONS = (AGENTIC_R12_600, AGENTIC_R12_450_RECOVERY, AGENTIC_R12_400)
R12_FULL_CAMPAIGNS = (AGENTIC_R12_FULL, *R12_CONTINUATIONS)
DIAGNOSTIC_AGENTIC_CAMPAIGNS = (
    AGENTIC_R10_DIAGNOSTIC,
    AGENTIC_R11_DIAGNOSTIC,
)
AGENTIC_CAMPAIGNS = (
    AGENTIC_CAMPAIGN,
    AGENTIC_R4_CAMPAIGN,
    AGENTIC_R5_CAMPAIGN,
    AGENTIC_R6_CAMPAIGN,
    AGENTIC_R7_CAMPAIGN,
    AGENTIC_R8_CAMPAIGN,
    AGENTIC_R9_CAMPAIGN,
    AGENTIC_R10_CAMPAIGN,
    AGENTIC_R12_FULL,
    AGENTIC_R12_600,
    AGENTIC_R12_450_RECOVERY,
    AGENTIC_R12_400,
    *ENTERPRISE_ATLAS_CAMPAIGNS,
    *DIAGNOSTIC_AGENTIC_CAMPAIGNS,
)
EVIDENCE_CAMPAIGNS = (
    "beaver-dw-native-evidence-20261125",
    "beaver-dw-native-evidence-r2-20261125",
    "beaver-dw-native-evidence-r3-20261125",
    EVIDENCE_TEXT_CAMPAIGN,
)
EVIDENCE_INPUT_CAMPAIGNS = (*EVIDENCE_CAMPAIGNS, *AGENTIC_CAMPAIGNS)
WAREHOUSE_CAMPAIGNS = {
    **{f"beaver-dw-{arm}-20261124": arm for arm in WAREHOUSE_ARMS if arm != "native-agentic"},
    **dict.fromkeys(EVIDENCE_CAMPAIGNS, "native-evidence"),
    **dict.fromkeys(AGENTIC_CAMPAIGNS, "native-agentic"),
}
NAME = os.environ.get("TEXT2SQL_DW_CAMPAIGN", ORIGINAL_NAME)
WAREHOUSE_ARM = WAREHOUSE_CAMPAIGNS.get(NAME)
if NAME not in {
    ORIGINAL_NAME,
    RECOVERY_NAME,
    POWER_CPU_NAME,
    POWER_HYBRID_NAME,
    *WAREHOUSE_CAMPAIGNS,
}:
    raise ValueError("Unknown BEAVER DW campaign")
DIRECTORY = ROOT / "data/artifacts/experiments" / NAME
WSL_JOURNALS = Path.home() / ".local/state/agentic-text2sql" / NAME
RECOVERY_POLL_MS = 100
LOCAL = ROOT / "datasets/beaver_may2025_dw/local"
DATABASE = LOCAL / "dw.sqlite"
V6_CONFIG = ROOT / "configs/experiments/v6_contracts_cpu300.json"
PROFILE = PROFILES[
    {
        POWER_CPU_NAME: ProfileName.QWEN_CPU_600_STABLE,
        POWER_HYBRID_NAME: ProfileName.QWEN_HYBRID450_G8_B8,
        AGENTIC_R9_CAMPAIGN: ProfileName.QWEN_HYBRID450_G8_B8_AGENTIC,
        AGENTIC_R10_CAMPAIGN: ProfileName.QWEN_HYBRID450_G8_B8_AGENTIC,
        AGENTIC_R10_DIAGNOSTIC: ProfileName.QWEN_HYBRID450_G8_B8_AGENTIC,
        AGENTIC_R11_DIAGNOSTIC: ProfileName.QWEN_HYBRID450_G8_B8_AGENTIC,
        AGENTIC_R12_FULL: ProfileName.QWEN_HYBRID450_G8_B8_AGENTIC,
        AGENTIC_R12_600: ProfileName.QWEN_HYBRID600_G8_B8_AGENTIC,
        AGENTIC_R12_450_RECOVERY: ProfileName.QWEN_HYBRID450_G8_B8_AGENTIC,
        AGENTIC_R12_400: ProfileName.QWEN_HYBRID400_G8_B8_AGENTIC,
        ENTERPRISE_V2_PILOT: ProfileName.QWEN_HYBRID700_G4_B8_AGENTIC,
        ENTERPRISE_V2_PAIRED: ProfileName.QWEN_HYBRID700_G4_B8_AGENTIC,
        ADJACENT_PAIRED: ProfileName.QWEN_HYBRID400_G8_B8_AGENTIC,
        ADJACENT_PAIRED_500: ProfileName.QWEN_HYBRID500_G8_B8_AGENTIC,
        ADJACENT_STARTUP: ProfileName.QWEN_HYBRID500_G8_B8_AGENTIC,
    }.get(
        NAME,
        ProfileName.QWEN_HYBRID450_G8_B8 if WAREHOUSE_ARM else ProfileName.QWEN_HYBRID600_G8_B8,
    )
]
STATE = DIRECTORY / "state.json"
PLAN = DIRECTORY / "plan.json"
QUESTIONS = DIRECTORY / "questions.json"
PREDICTIONS = DIRECTORY / "predictions.jsonl"
PAUSE = DIRECTORY / "pause-request.json"
REFERENCE = LOCAL / "reference-results.json"
MYSQL_CATALOG = DIRECTORY / "mysql-catalog.json"
MYSQL_DUMP = LOCAL / "dw_mysql_dump.zip"
RELATION_PROFILE = DIRECTORY / "relation-profile.json"
WAREHOUSE_EPOCH = 1795088578
WAREHOUSE_BUNDLE = DIRECTORY / "warehouse-evidence.json"
DIAGNOSTIC_TARGET = 40
DIAGNOSTIC_MATCHES = 17
DIAGNOSTIC_SCORES = DIRECTORY / "scores-diagnostic.json"
PILOT_REFERENCE = DIRECTORY / "pilot-reference.json"
PILOT_SCORES = DIRECTORY / "scores-pilot.json"
VALUE_INDEX = DIRECTORY / "cell-values.sqlite"
ATLAS = DIRECTORY / "warehouse-atlas.json"
R12_SCORES = DIRECTORY.parent / AGENTIC_R12_400 / "scores.json"
PAIRED_GATE = DIRECTORY / "paired-gate.json"
ADJACENT_ROSTER = DIRECTORY.parent / "beaver-dw-intent-shadow-20261209" / "holdout-roster.json"
STARTUP_SOURCE = DIRECTORY.parent / ADJACENT_PAIRED_500
PLAN_TARGET = (
    121
    if NAME in (*R12_FULL_CAMPAIGNS, *PAIRED_CAMPAIGNS)
    else 4
    if NAME == AGENTIC_R11_DIAGNOSTIC
    else 5
    if NAME == AGENTIC_R10_DIAGNOSTIC
    else 1
    if NAME in AGENTIC_CAMPAIGNS
    else 94
    if NAME == POWER_CPU_NAME
    else 121
)


def order_evidence_cohort(queries: list[dict[str, str]]) -> list[dict[str, str]]:
    return sorted(
        queries,
        key=lambda row: hashlib.sha256(
            ("warehouse-diagnostic-v1\0" + row["question"] + "\0" + row["case_id"]).encode()
        ).digest(),
    )


URL = "http://127.0.0.1:11435"
MODEL_MANIFEST = Path(
    "/mnt/c/Users/ADMIN/.ollama/models/manifests/registry.ollama.ai/library/qwen3/14b-q4_K_M"
)
NATIVE_SCRIPTS = tuple(sorted((ROOT / "scripts").glob("windows_*.ps1")))


def read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def paired_cohort() -> tuple[str, ...]:
    if NAME not in ADJACENT_CAMPAIGNS:
        return ENTERPRISE_COHORT
    roster = read(ADJACENT_ROSTER)
    if roster["historical_baseline_sha256"] != digest(R12_SCORES):
        raise ValueError("Paired roster baseline fingerprint differs")
    controls = roster["regression_controls_from_r12"]
    failures = roster["stable_reference_r12_execution_failure"]
    mismatches = roster["stable_reference_r12_mismatch"]
    cohort = (*controls, *failures, *mismatches)
    if (len(controls), len(failures), len(mismatches), len(set(cohort))) != (3, 12, 12, 27):
        raise ValueError("Adjacent paired roster needs 24 diagnostic cases and three controls")
    return cohort


def freeze_startup_recovery(
    identity: dict[str, Any], queries: list[dict[str, str]]
) -> dict[str, Any]:
    previous = read(STARTUP_SOURCE / PLAN.name)
    state = read(STARTUP_SOURCE / STATE.name)
    completed = prediction_prefix(
        STARTUP_SOURCE / PREDICTIONS.name, [query["case_id"] for query in queries]
    )
    if (
        state["phase"] != "FAILED"
        or state["completed"] != completed
        or completed != 4
        or state["target"] != completed + 1
        or not ("Get-NetTCPConnection" in state["reason"] or "startup timeout" in state["reason"])
        or list(STARTUP_SOURCE.rglob("*.resource-stop.json"))
        or (STARTUP_SOURCE / "cases" / queries[completed]["case_id"]).exists()
    ):
        raise ValueError("Startup transport recovery requires the documented pre-inference failure")
    allowed = {"scripts/run_guarded_beaver_dw.py", "scripts/tmux_benchmarks.py"}
    changed = {
        Path(path).relative_to(ROOT).as_posix()
        for path in set(identity["files"]) | set(previous["identity"]["files"])
        if identity["files"].get(path) != previous["identity"]["files"].get(path)
    }
    if not changed <= allowed or identity["head"] != previous["identity"]["head"]:
        raise ValueError("Startup recovery changed more than the two launchers")
    paths = [
        STARTUP_SOURCE / name
        for name in (
            "state.json",
            "plan.json",
            "predictions.jsonl",
            "backend.json",
            "scores-pilot.json",
        )
    ]
    for artifact, key in (
        (QUESTIONS, "questions_sha256"),
        (WAREHOUSE_BUNDLE, "warehouse_evidence_sha256"),
        (VALUE_INDEX, "value_index_sha256"),
        (MYSQL_CATALOG, "mysql_catalog_sha256"),
        (ATLAS, "atlas_sha256"),
        (PILOT_REFERENCE, "pilot_reference_sha256"),
        (MYSQL_DUMP, "mysql_dump_sha256"),
    ):
        if digest(artifact) != previous[key]:
            raise ValueError(f"Startup recovery input changed: {artifact.name}")
    paths.extend(STARTUP_SOURCE.glob("startup-timeout-20261210*.json"))
    for name in allowed:
        original = STARTUP_SOURCE / "frozen-launcher-source" / Path(name).name
        if digest(original) != previous["identity"]["files"][str(ROOT / name)]:
            raise ValueError("Archived original launcher differs from the frozen identity")
        paths.append(original)
    return {
        "name": ADJACENT_PAIRED_500,
        "completed": completed,
        "backend": read(STARTUP_SOURCE / "backend.json"),
        "files": {str(path): digest(path) for path in paths},
    }


def freeze_recovery(identity: dict[str, Any]) -> dict[str, Any]:
    old = DIRECTORY.parent / ORIGINAL_NAME
    prior = read(old / "plan.json")
    state = read(old / "state.json")
    latch = old / "cases/dw-084/guard.resource-stop.json"
    evidence = read(latch)
    if (
        state["phase"] != "RESOURCE_STOP"
        or state["completed"] != 83
        or evidence["reason"] != "monitor failure: ValueError: GPU sensor stream sample stale"
        or not evidence["resource_stop"]
        or evidence["cleanup_error"] is not None
    ):
        raise ValueError("The original campaign is not the expected stopped sensor incident")
    if digest(QUESTIONS) != prior["questions_sha256"]:
        raise ValueError("Recovery cohort differs from the original")
    cases = [row["case_id"] for row in read(QUESTIONS)]
    if prediction_prefix(old / "predictions.jsonl", cases) != 83:
        raise ValueError("Recovery requires the unchanged 83-case prefix")
    frozen = prior["identity"]
    allowed = {
        str(ROOT / path)
        for path in (
            "src/agentic_text2sql/gpu_monitor.py",
            "src/agentic_text2sql/resource_guard.py",
            "scripts/run_guarded_beaver_dw.py",
            "tests/unit/test_gpu_monitor.py",
        )
    }
    if (
        frozen["head"] != identity["head"]
        or {
            path
            for path in frozen["files"].keys() | identity["files"].keys()
            if frozen["files"].get(path) != identity["files"].get(path)
        }
        - allowed
    ):
        raise ValueError("Recovery may change only the sensor transport and checkpoint handling")
    protected = (old / "plan.json", old / "state.json", old / "predictions.jsonl", latch)
    return {
        "name": ORIGINAL_NAME,
        "completed": 83,
        "files": {str(path): digest(path) for path in protected},
        "backend": read(old / "backend.json"),
    }


def freeze_power_recovery(identity: dict[str, Any]) -> dict[str, Any]:
    old = DIRECTORY.parent / RECOVERY_NAME
    incident_path = DIRECTORY.parent / "beaver-dw-power-stop-20261120/incident.json"
    incident = read(incident_path)
    prior = read(old / "plan.json")
    state = read(old / "state.json")
    evidence = read(old / "cases/dw-094/guard.resource-stop.json")
    if (
        state["phase"] != "RESOURCE_STOP"
        or incident["interrupted"] != "dw-094"
        or incident["completed"] != 93
        or state["completed"] != 93
        or not evidence["resource_stop"]
        or evidence["cleanup_error"] is not None
        or evidence["observed_peak"]["gpu_power_w"] < PROFILE.limits.maximum_gpu_power_w
        or digest(QUESTIONS) != prior["questions_sha256"]
    ):
        raise ValueError("Expected the stopped power incident and its original 93-case cohort")
    sources = [{"name": ORIGINAL_NAME, "completed": 83}, {"name": RECOVERY_NAME, "completed": 10}]
    protected = {**incident["protected_sha256"], str(incident_path): digest(incident_path)}
    allowed = {str(Path(__file__).resolve())}
    frozen = prior["identity"]
    if NAME == POWER_HYBRID_NAME:
        cpu = DIRECTORY.parent / POWER_CPU_NAME
        cpu_state = read(cpu / "state.json")
        cpu_plan = read(cpu / "plan.json")
        cpu_output = cpu / "predictions.jsonl"
        if (
            cpu_state["phase"] != "PHASE_COMPLETE"
            or cpu_state["completed"] != 94
            or cpu_plan["target"] != 94
            or cpu_plan["questions_sha256"] != prior["questions_sha256"]
            or cpu_plan["child"]["settings_environment"]["TEXT2SQL_OLLAMA_NUM_GPU"] != "0"
            or prediction_prefix(cpu_output, ["dw-094"]) != 1
            or list(cpu.rglob("*.resource-stop.json"))
        ):
            raise ValueError("The separate CPU phase must complete dw-094 first")
        row = json.loads(cpu_output.read_text(encoding="utf-8"))
        backend = read(old / "backend.json")
        if (
            row["residency"]["size_vram"] != 0
            or row["resources"]["resource_stop"]
            or row["resources"]["cleanup_error"] is not None
            or read(cpu / "backend.json") != backend
            or any(digest(Path(path)) != sha for path, sha in cpu_plan["recovery"]["files"].items())
        ):
            raise ValueError("The CPU phase must have clean residency, cleanup and frozen inputs")
        sources.append({"name": POWER_CPU_NAME, "completed": 1})
        protected.update(
            {
                str(cpu / f): digest(cpu / f)
                for f in ("state.json", "plan.json", "predictions.jsonl", "backend.json")
            }
        )
        frozen = cpu_plan["identity"]
        allowed.update(
            str(ROOT / path)
            for path in (
                "src/agentic_text2sql/hardware.py",
                "src/agentic_text2sql/settings.py",
                "tests/unit/test_hybrid600_profile.py",
                "tests/unit/test_cpu_stability_profile.py",
                "tests/unit/test_guarded_acceptance.py",
            )
        )
    changed = {
        path
        for path in frozen["files"].keys() | identity["files"].keys()
        if frozen["files"].get(path) != identity["files"].get(path)
    }
    if frozen["head"] != identity["head"] or changed - allowed:
        raise ValueError("Power remediation permits only the named campaign and profile changes")
    if any(digest(Path(path)) != sha for path, sha in incident["protected_sha256"].items()):
        raise ValueError("Power stop evidence changed")
    cases = [row["case_id"] for row in read(QUESTIONS)]
    first = DIRECTORY.parent / ORIGINAL_NAME / "predictions.jsonl"
    second = old / "predictions.jsonl"
    if prediction_prefix(first, cases) != 83 or prediction_prefix(second, cases[83:]) != 10:
        raise ValueError("The original 83 and the subsequent 10 predictions must be intact")
    return {
        "name": RECOVERY_NAME,
        "completed": sum(s["completed"] for s in sources),
        "files": protected,
        "sources": sources,
        "backend": read(old / "backend.json"),
    }


def make_grounding(catalog: CatalogSnapshot) -> GroundingService:
    documents = build_documents(catalog)
    retriever = HybridRetriever(
        catalog.db_id, catalog.catalog_hash, documents, KeywordIndex(documents)
    )
    return GroundingService(retriever, catalog, mode="bm25", top_k=30, token_budget=1000)


def warehouse_client() -> MySQLClient:
    return MySQLClient(MySQLTarget(MYSQL, "dw", "beaver_eval", PIPE, "PIPE"), epoch=WAREHOUSE_EPOCH)


def warehouse_grounding(
    catalog: CatalogSnapshot, snapshot_id: str | None = None
) -> GroundingService | WarehouseGrounder | WarehouseContext:
    if WAREHOUSE_ARM == "native-bm25":
        return make_grounding(catalog)
    if NAME in EVIDENCE_INPUT_CAMPAIGNS:
        bundle = WarehouseEvidence.model_validate_json(WAREHOUSE_BUNDLE.read_bytes())
        return WarehouseContext(catalog, bundle, snapshot_id or read(PLAN)["mysql_dump_sha256"])
    profiled = ()
    if RELATION_PROFILE.exists():
        profile = RelationshipProfile.model_validate_json(
            RELATION_PROFILE.read_text(encoding="utf-8")
        )
        profiled = admitted_profile(catalog, profile)
    return WarehouseGrounder(catalog, profiled=profiled)


def apply_output_review(request: ProjectionInput) -> tuple[str, str]:
    """Use the November 14 full arm and its existing precedence on fresh SQL."""
    policy = SQLSafetyPolicy(resolve_derived_columns=True)

    def admitted(contract: RepairContract) -> str | None:
        sql = contract.planned_sql
        return (
            sql
            if contract.eligible and sql and policy.evaluate(sql, request.catalog).allowed
            else None
        )

    if not explicit_output_disjunction(request.question):
        previous = admitted(review_projection(request).contract)
        if previous is None:
            previous = admitted(
                OutputEvidenceReviewer(request).review(morphology=True, roles=True).contract
            )
        if previous and previous != request.sql:
            return previous, "output_evidence"
    clause = admitted(OutputClauseReviewer(request).review().decision.contract)
    return (clause, "output_clauses") if clause and clause != request.sql else (request.sql, "a1")


def prepare(
    evidence_path: Path | None = None,
    pilot_case_id: str | None = None,
    value_index_path: Path | None = None,
) -> None:
    if PLAN.exists() or PREDICTIONS.exists():
        raise ValueError("Campaign already frozen")
    if WAREHOUSE_ARM:
        DIRECTORY.mkdir(parents=True, exist_ok=True)
        with mysql_instance(LOCAL, DIRECTORY / "preflight-mysql.log"):
            catalog = inspect_mysql(warehouse_client())
            if NAME == ADJACENT_STARTUP:
                frozen_atlas = STARTUP_SOURCE / ATLAS.name
                WarehouseSemanticAtlas.load(frozen_atlas, catalog)
                shutil.copyfile(frozen_atlas, ATLAS)
            elif NAME in ENTERPRISE_ATLAS_CAMPAIGNS:
                build_warehouse_atlas(warehouse_client(), catalog).save(ATLAS)
            if NAME in AGENTIC_CAMPAIGNS:
                if VALUE_INDEX.exists():
                    raise ValueError("Agentic value index already exists")
                if value_index_path is not None:
                    CellValueIndex(value_index_path, catalog)
                    shutil.copyfile(value_index_path, VALUE_INDEX)
                    atomic_json(
                        DIRECTORY / "cell-values-build.json",
                        {"copied_from": str(value_index_path), "sha256": digest(VALUE_INDEX)},
                    )
                else:
                    stats = build_mysql_value_index(warehouse_client(), catalog, VALUE_INDEX)
                    atomic_json(DIRECTORY / "cell-values-build.json", stats)
        snapshot_id = digest(MYSQL_DUMP)
        if RELATION_PROFILE.exists():
            profile = RelationshipProfile.model_validate_json(
                RELATION_PROFILE.read_text(encoding="utf-8")
            )
            if profile.snapshot_id != snapshot_id or WAREHOUSE_ARM == "native-bm25":
                raise ValueError("The relationship profile must match this candidate snapshot/arm")
        atomic_json(MYSQL_CATALOG, catalog.model_dump(mode="json"))
        if NAME in EVIDENCE_INPUT_CAMPAIGNS:
            if evidence_path is None:
                raise ValueError("Provide the independently built snapshot evidence file")
            bundle = WarehouseEvidence.model_validate_json(evidence_path.read_bytes())
            bundle.validate_catalog(catalog, snapshot_id)
            atomic_json(WAREHOUSE_BUNDLE, bundle.model_dump(mode="json"))
        grounding = warehouse_grounding(catalog, snapshot_id)
        source = {"sqlite_sha256": None}
    else:
        source = read(LOCAL / "sqlite-import.json")
        if source["sqlite_sha256"] != digest(DATABASE):
            raise ValueError("SQLite database SHA-256 differs from import report")
        catalog = SQLiteIntrospector().inspect(DATABASE, "dw")
        grounding = make_grounding(catalog)
    reference = read(REFERENCE)
    if reference["finished"] != 121 or not any("error" not in r for r in reference["results"]):
        raise ValueError("Run the native reference audit to completion first")
    queries = [
        {"case_id": row["case_id"], "question": row["question"]} for row in catalog_queries(LOCAL)
    ]
    if [r["case_id"] for r in queries] != [r["case_id"] for r in reference["results"]]:
        raise ValueError("Reference audit order differs from the frozen author cohort")
    if NAME in EVIDENCE_INPUT_CAMPAIGNS:
        queries = order_evidence_cohort(queries)
    if NAME in PAIRED_CAMPAIGNS:
        cohort = paired_cohort()
        if pilot_case_id != cohort[0]:
            raise ValueError("Use the first case of the pinned paired cohort")
        baseline = read(R12_SCORES)
        if baseline["snapshot_id"] != snapshot_id or baseline["epoch_utc"] != WAREHOUSE_EPOCH:
            raise ValueError("Paired baseline differs from the MySQL snapshot or epoch")
        by_id = {row["case_id"]: row for row in queries}
        queries = [by_id[case_id] for case_id in cohort] + [
            row for row in queries if row["case_id"] not in cohort
        ]
    if NAME in (*DIAGNOSTIC_AGENTIC_CAMPAIGNS, *R12_FULL_CAMPAIGNS):
        # The earlier calibration case and the known unstable reference go after the holdout.
        queries.sort(key=lambda row: row["case_id"] in {"dw-064", "dw-007"})
        if pilot_case_id != queries[0]["case_id"]:
            raise ValueError("Use the first case of the pinned diagnostic order")
    if NAME in AGENTIC_CAMPAIGNS:
        pilot = next((row for row in queries if row["case_id"] == pilot_case_id), None)
        if pilot is None:
            raise ValueError("Select a reviewed BEAVER DW case for the guarded pilot")
        queries.remove(pilot)
        queries.insert(0, pilot)
    neutral = LogicalPlan(question_language="other", task_type="lookup")
    grounding_stats = []
    for row in queries:
        question = row["question"]
        if NAME in AGENTIC_CAMPAIGNS:
            assert isinstance(grounding, WarehouseContext)
            directory_budget = int(Settings.model_fields["agentic_input_token_budget"].default)
            directory_budget -= 360
            cards = render_table_directory_cards(
                catalog,
                question,
                evidence=grounding.evidence,
                token_budget=directory_budget,
            )
            grounding_stats.append(
                {
                    "case_id": row["case_id"],
                    "directory_tokens_estimate": enforce_prompt_budget(cards, directory_budget),
                }
            )
            continue
        if isinstance(grounding, WarehouseContext):
            context, prompt = evidence_prompt(
                grounding,
                question,
                2800,
                sql_text=NAME == EVIDENCE_TEXT_CAMPAIGN,
            )
        else:
            if isinstance(grounding, WarehouseGrounder):
                context = grounding.ground(question)
            else:
                context = grounding.ground(question, neutral)
            if WAREHOUSE_ARM:
                prompt = render_prompt(
                    question, context.rendered_context, planned=WAREHOUSE_ARM == "native-planned"
                )
            else:
                context = complete_empty_relation_context(catalog, context, token_budget=1000)
                prompt = build_a1_prompt(build_evidence(question, catalog, context, ""))
        grounding_stats.append(
            {
                "case_id": row["case_id"],
                "prompt_tokens_estimate": enforce_prompt_budget(prompt, 2800),
                "retrieved_tables": len(context.selected_tables),
            }
        )
    atomic_text(QUESTIONS, json.dumps(queries, ensure_ascii=False, indent=2) + "\n")
    atomic_json(DIRECTORY / "grounding-preflight.json", {"cases": grounding_stats})
    if NAME in AGENTIC_CAMPAIGNS:
        if NAME in PAIRED_CAMPAIGNS:
            pilot_audit_count = len(paired_cohort())
        else:
            pilot_audit_count = 1 if NAME in R12_FULL_CAMPAIGNS else PLAN_TARGET
        placeholder = DIRECTORY / "pilot-reference-only.jsonl"
        atomic_text(
            placeholder,
            "".join(
                json.dumps({"case_id": row["case_id"], "arm": WAREHOUSE_ARM}) + "\n"
                for row in queries[:pilot_audit_count]
            ),
        )
        if NAME == ADJACENT_STARTUP:
            shutil.copyfile(STARTUP_SOURCE / PILOT_REFERENCE.name, PILOT_REFERENCE)
            shutil.copyfile(STARTUP_SOURCE / PILOT_SCORES.name, PILOT_SCORES)
        else:
            audit_pilot(placeholder, PILOT_REFERENCE, count=pilot_audit_count)
    config = read(V6_CONFIG)
    pinned_digest = config["model_digests"]["generation"]
    if digest(MODEL_MANIFEST) != pinned_digest:
        raise ValueError("Installed model manifest differs from the V6 model digest")
    environment = {
        **config["settings_environment"],
        **PROFILE.ollama_environment(),
        "OLLAMA_BASE_URL": URL,
        "TEXT2SQL_GENERATION_MODEL_DIGEST": pinned_digest,
    }
    if NAME in AGENTIC_CAMPAIGNS:
        # Leave time for the worker to serialize the winner and unload before SIGTERM.
        environment.update(
            TEXT2SQL_AGENTIC_CASE_DEADLINE_SECONDS=str(PROFILE.run_deadline_seconds - 60),
            TEXT2SQL_AGENTIC_VALUE_INDEX_PATH=str(VALUE_INDEX),
        )
    if NAME in ENTERPRISE_ATLAS_CAMPAIGNS:
        environment["TEXT2SQL_AGENTIC_ATLAS_PATH"] = str(ATLAS)
    if NAME in ADJACENT_CAMPAIGNS:
        environment.update(
            TEXT2SQL_AGENTIC_ADJACENT_SCHEMA="true",
            TEXT2SQL_AGENTIC_INTENT_SHADOW="true",
        )
    child = ExperimentPlan(
        name=NAME,
        suite="spider",
        variant=WAREHOUSE_ARM or "beaver-dw-v6-bm25",
        root=str(ROOT),
        report=str(DIRECTORY / "dw.json"),
        predictions=str(PREDICTIONS),
        wrapper_args=(),
        settings_environment=environment,
        dotenv_sha256=dotenv_hash(),
    )
    settings = Settings(_env_file=None, **child.settings_environment)
    identity = source_identity(ROOT, V6_CONFIG)
    recovery = None
    if NAME == ADJACENT_STARTUP:
        recovery = freeze_startup_recovery(identity, queries)
    elif NAME == RECOVERY_NAME:
        recovery = freeze_recovery(identity)
    elif NAME in {POWER_CPU_NAME, POWER_HYBRID_NAME}:
        recovery = freeze_power_recovery(identity)
    elif NAME == AGENTIC_R12_600:
        previous = DIRECTORY.parent / AGENTIC_R12_FULL
        previous_state = read(previous / STATE.name)
        completed = prediction_prefix(
            previous / PREDICTIONS.name, [row["case_id"] for row in queries]
        )
        if (
            previous_state["phase"] != "RESOURCE_STOP"
            or completed != previous_state["completed"]
            or not 0 < completed < len(queries)
        ):
            raise ValueError("The stopped R12 checkpoint does not agree with its roster")
        latch = previous / "cases" / queries[completed]["case_id"] / "guard.resource-stop.json"
        stopped = read(latch)
        if "GPU stream sampling gap" not in stopped["reason"] or stopped["cleanup_error"]:
            raise ValueError("Continuation requires the documented R12 sensor-gap stop")
        if (
            any(
                digest(previous / path.name) != digest(path)
                for path in (QUESTIONS, WAREHOUSE_BUNDLE, VALUE_INDEX, MYSQL_CATALOG)
            )
            or read(previous / PLAN.name)["mysql_dump_sha256"] != snapshot_id
        ):
            raise ValueError("R12 continuation inputs changed")
        recovery = {
            "name": AGENTIC_R12_FULL,
            "completed": completed,
            "backend": read(previous / "backend.json"),
            "files": {
                str(path): digest(path)
                for path in (
                    previous / STATE.name,
                    previous / PLAN.name,
                    previous / PREDICTIONS.name,
                    latch,
                )
            },
        }
    elif NAME in {AGENTIC_R12_450_RECOVERY, AGENTIC_R12_400}:
        previous_name = (
            AGENTIC_R12_600 if NAME == AGENTIC_R12_450_RECOVERY else AGENTIC_R12_450_RECOVERY
        )
        previous = DIRECTORY.parent / previous_name
        previous_plan = read(previous / PLAN.name)
        inherited = previous_plan["recovery"]
        offset = inherited["completed"]
        ids = [row["case_id"] for row in queries]
        added = prediction_prefix(previous / PREDICTIONS.name, ids[offset:])
        completed = offset + added
        state = read(previous / STATE.name)
        if (
            state["phase"] != "RESOURCE_STOP"
            or state["completed"] != completed
            or not 0 < offset < completed < len(ids)
        ):
            raise ValueError("R12 power-stop checkpoint coverage disagrees")
        latch = previous / "cases" / ids[completed] / "guard.resource-stop.json"
        native = previous / "server.resource-stop.json"
        guard_stop = read(latch)
        native_stop = read(native)
        # Native teardown can close the backend before the WSL unload request.
        unload_after_native_stop = (
            NAME == AGENTIC_R12_400
            and guard_stop["cleanup_error"] == " model unload failed: RemoteProtocolError"
            and str(native) in guard_stop["reason"]
        )
        if (
            not guard_stop["resource_stop"]
            or (NAME == AGENTIC_R12_450_RECOVERY and not state["reason"].startswith("GPU power"))
            or (guard_stop["cleanup_error"] and not unload_after_native_stop)
            or not native_stop["cleanup_complete"]
            or "power observed=" not in native_stop["reason"]
        ):
            raise ValueError("R12 requires the documented power stop and clean cleanup")
        if (
            any(
                digest(previous / path.name) != digest(path)
                for path in (QUESTIONS, WAREHOUSE_BUNDLE, VALUE_INDEX, MYSQL_CATALOG)
            )
            or previous_plan["mysql_dump_sha256"] != snapshot_id
            or any(digest(Path(path)) != sha for path, sha in inherited["files"].items())
        ):
            raise ValueError("R12 inputs or prior evidence changed")
        recovery = {
            "name": previous_name,
            "completed": completed,
            "backend": read(previous / "backend.json"),
            "files": {
                **inherited["files"],
                **{
                    str(path): digest(path)
                    for path in (
                        previous / STATE.name,
                        previous / PLAN.name,
                        previous / PREDICTIONS.name,
                        latch,
                        native,
                    )
                },
            },
            "sources": [
                *inherited.get("sources", [{"name": inherited["name"], "completed": offset}]),
                {"name": previous_name, "completed": added},
            ],
        }
    if recovery:
        prior = read(DIRECTORY.parent / recovery["name"] / "plan.json")
        compute_keys = {
            POWER_CPU_NAME: {
                "TEXT2SQL_GPU_EXECUTION_PROFILE",
                "TEXT2SQL_OLLAMA_NUM_GPU",
                "TEXT2SQL_OLLAMA_NUM_BATCH",
            },
            POWER_HYBRID_NAME: {"TEXT2SQL_GPU_EXECUTION_PROFILE"},
            ADJACENT_STARTUP: {
                "TEXT2SQL_AGENTIC_VALUE_INDEX_PATH",
                "TEXT2SQL_AGENTIC_ATLAS_PATH",
            },
            **dict.fromkeys(
                R12_CONTINUATIONS,
                (
                    "TEXT2SQL_GPU_EXECUTION_PROFILE",
                    "TEXT2SQL_AGENTIC_VALUE_INDEX_PATH",
                ),
            ),
        }.get(NAME, set())
        previous_env = prior["child"]["settings_environment"]
        if (
            {k: v for k, v in previous_env.items() if k not in compute_keys}
            != {k: v for k, v in child.settings_environment.items() if k not in compute_keys}
            or prior["sqlite_sha256"] != source["sqlite_sha256"]
            or prior["reference_sha256"] != digest(REFERENCE)
            or prior["catalog_hash"] != catalog.catalog_hash
            or prior["model_digest"] != pinned_digest
            or prior["native_guard_sha256"] != {str(path): digest(path) for path in NATIVE_SCRIPTS}
        ):
            raise ValueError("Recovery must retain the original runtime inputs and native guard")
    atomic_json(
        PLAN,
        {
            "child": child.model_dump(mode="json"),
            "identity": identity,
            "recovery": recovery,
            "target": PLAN_TARGET,
            "settings": settings.model_dump(mode="json"),
            "questions_sha256": digest(QUESTIONS),
            "sqlite_sha256": source["sqlite_sha256"],
            "catalog_hash": catalog.catalog_hash,
            "reference_sha256": digest(REFERENCE),
            "native_guard_sha256": {str(path): digest(path) for path in NATIVE_SCRIPTS},
            "model_digest": pinned_digest,
            **({"atlas_sha256": digest(ATLAS)} if NAME in ENTERPRISE_ATLAS_CAMPAIGNS else {}),
            **({"paired_baseline_sha256": digest(R12_SCORES)} if NAME in PAIRED_CAMPAIGNS else {}),
            **(
                {"paired_roster_sha256": digest(ADJACENT_ROSTER)}
                if NAME in ADJACENT_CAMPAIGNS
                else {}
            ),
            **(
                {
                    "mysql_dump_sha256": snapshot_id,
                    "mysql_client_sha256": digest(MYSQL),
                    "mysql_catalog_sha256": digest(MYSQL_CATALOG),
                    "relation_profile_sha256": digest(RELATION_PROFILE)
                    if RELATION_PROFILE.exists()
                    else None,
                    "mysql_epoch": WAREHOUSE_EPOCH,
                    "warehouse_evidence_sha256": digest(WAREHOUSE_BUNDLE)
                    if NAME in EVIDENCE_INPUT_CAMPAIGNS
                    else None,
                }
                if WAREHOUSE_ARM
                else {}
            ),
            **(
                {
                    "pilot_reference_sha256": digest(PILOT_REFERENCE),
                    "value_index_sha256": digest(VALUE_INDEX),
                }
                if NAME in AGENTIC_CAMPAIGNS
                else {}
            ),
        },
    )
    atomic_json(
        STATE,
        {
            "phase": "READY",
            "completed": recovery["completed"] if recovery else 0,
            "total": 121,
            "target": PLAN_TARGET,
        },
    )


def worker(index: int, output: Path) -> None:
    if os.environ.get("TEXT2SQL_GUARDED_RUN", "").lower() != "true":
        raise ValueError("This worker requires the continuously monitored resource guard")
    settings = Settings(_env_file=None)
    catalog = (
        CatalogSnapshot.model_validate_json(MYSQL_CATALOG.read_text(encoding="utf-8"))
        if WAREHOUSE_ARM
        else SQLiteIntrospector().inspect(DATABASE, "dw")
    )
    case = read(QUESTIONS)[index]
    stopped = threading.Event()
    resident: dict[str, object] = {}

    def observe_residency() -> None:
        with httpx.Client(base_url=URL, timeout=2) as client:
            while not stopped.wait(0.5):
                try:
                    response = client.get("/api/ps")
                    response.raise_for_status()
                    for model in response.json()["models"]:
                        gpu_size = model["size_vram"]
                        intended = (
                            gpu_size == 0 and model["size"] > 0
                            if settings.ollama_num_gpu == 0
                            else 0 < gpu_size < model["size"]
                        )
                        if intended and model.get("digest") == settings.generation_model_digest:
                            resident.update(model)
                except (httpx.HTTPError, KeyError, ValueError):
                    continue

    observer = threading.Thread(target=observe_residency, daemon=True)
    observer.start()
    try:
        began = time.monotonic()
        with OllamaProvider(settings) as provider:
            if WAREHOUSE_ARM:
                run_settings = (
                    settings.model_copy(
                        update={"agentic_step_trace_path": output.with_name("steps.jsonl")}
                    )
                    if WAREHOUSE_ARM == "native-agentic"
                    else settings
                )
                native_result = WarehouseQueryService(
                    provider,
                    run_settings,
                    warehouse_client(),
                    catalog,
                    warehouse_grounding(catalog),
                    arm=WAREHOUSE_ARM,
                    evidence_sql_text=NAME == EVIDENCE_TEXT_CAMPAIGN,
                ).run(case["question"])
            else:
                result = A1QueryService(
                    provider, settings, grounding=make_grounding(catalog), correction_enabled=True
                ).run(case["question"], DATABASE, catalog)
            telemetry = asdict(provider.telemetry)
    finally:
        stopped.set()
        observer.join(timeout=3)
    if WAREHOUSE_ARM:
        atomic_json(
            output,
            {
                **native_result.model_dump(mode="json"),
                "case_id": case["case_id"],
                "model_usage": telemetry,
                "residency": resident,
                "service_seconds": time.monotonic() - began,
            },
        )
        return
    trace = result.assessment or {}
    sql = (
        result.candidate.normalized_sql
        if result.status is DirectStatus.SUCCEEDED and result.candidate
        else None
    )
    reviewed_sql, origin = (
        apply_output_review(ProjectionInput(question=case["question"], catalog=catalog, sql=sql))
        if sql
        else (None, "a1")
    )
    atomic_json(
        output,
        {
            "case_id": case["case_id"],
            "status": result.status.value,
            "sql": reviewed_sql,
            "a1_sql": sql,
            "sql_origin": origin,
            "error_class": result.error_class,
            "message": result.safe_message,
            "latency_ms": result.latency_ms,
            "requests": trace.get("actual_generation_requests", 0),
            "prompts": trace.get("prompts", []),
            "schema_context": result.schema_context,
            "model_usage": telemetry,
            "residency": resident,
            "service_seconds": time.monotonic() - began,
        },
    )


def verify_run(plan: dict[str, Any]) -> int:
    if plan["identity"] != source_identity(ROOT, V6_CONFIG):
        raise ValueError("Frozen source/HEAD changed")
    inputs = [
        (QUESTIONS, "questions_sha256"),
        (REFERENCE, "reference_sha256"),
        (MODEL_MANIFEST, "model_digest"),
    ]
    if WAREHOUSE_ARM:
        inputs.extend(
            (
                (MYSQL_DUMP, "mysql_dump_sha256"),
                (MYSQL, "mysql_client_sha256"),
                (MYSQL_CATALOG, "mysql_catalog_sha256"),
            )
        )
        profile_hash = digest(RELATION_PROFILE) if RELATION_PROFILE.exists() else None
        if (
            profile_hash != plan["relation_profile_sha256"]
            or plan["mysql_epoch"] != WAREHOUSE_EPOCH
        ):
            raise ValueError("The frozen MySQL profile or epoch changed")
    else:
        inputs.append((DATABASE, "sqlite_sha256"))
    if NAME in EVIDENCE_INPUT_CAMPAIGNS:
        inputs.append((WAREHOUSE_BUNDLE, "warehouse_evidence_sha256"))
    if NAME in AGENTIC_CAMPAIGNS:
        inputs.append((PILOT_REFERENCE, "pilot_reference_sha256"))
        inputs.append((VALUE_INDEX, "value_index_sha256"))
    if NAME in ENTERPRISE_ATLAS_CAMPAIGNS:
        inputs.append((ATLAS, "atlas_sha256"))
    if NAME in PAIRED_CAMPAIGNS:
        inputs.append((R12_SCORES, "paired_baseline_sha256"))
    if NAME in ADJACENT_CAMPAIGNS:
        inputs.append((ADJACENT_ROSTER, "paired_roster_sha256"))
    for path, key in inputs:
        if digest(path) != plan[key]:
            raise ValueError(f"Frozen input changed: {path}")
    if {str(path): digest(path) for path in NATIVE_SCRIPTS} != plan["native_guard_sha256"]:
        raise ValueError("Frozen Windows guard scripts changed")
    if list(DIRECTORY.rglob("*.resource-stop.json")):
        raise ValueError("Resource stop latched; no retry")
    recovery = plan.get("recovery")
    if recovery and any(digest(Path(path)) != sha for path, sha in recovery["files"].items()):
        raise ValueError("Stopped source campaign evidence changed")
    prior = recovery["completed"] if recovery else 0
    return prior + prediction_prefix(
        PREDICTIONS, [case["case_id"] for case in read(QUESTIONS)[prior:]]
    )


def check_stale() -> None:
    for path in Path("/proc").glob("[0-9]*/comm"):
        try:
            name = path.read_text(encoding="utf-8").strip()
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if name in {"ollama", "llama-server", "llama-runner"}:
            raise ValueError(f"Existing local model process at {path.parent}")
    names = subprocess.check_output(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "Get-Process | Where-Object ProcessName -Match 'ollama|llama-server|llama-runner' "
            "| Select-Object -ExpandProperty Id",
        ],
        timeout=5,
        text=True,
    ).strip()
    if names:
        raise ValueError(f"Existing Windows model process: {names}")


def guarded_case(
    child: ExperimentPlan,
    owner: OwnedServer,
    index: int,
    location: Path,
) -> dict[str, Any]:
    location.mkdir(parents=True)
    result_path = location / "result.json"
    stopped = threading.Event()
    worker_pids: list[int] = []
    began = time.monotonic()
    timeout_at = began + PROFILE.run_deadline_seconds
    cooldown = threading.Event()
    journal_location = location
    gpu_monitor = None
    if NAME != ORIGINAL_NAME:
        journal_location = WSL_JOURNALS / location.name
        journal_location.mkdir(parents=True, exist_ok=False)
        gpu_monitor = GpuMonitor(
            poll_interval_ms=50 if NAME in R12_CONTINUATIONS else RECOVERY_POLL_MS
        )
        gpu_monitor.journal_path = journal_location / "guard.resource-stop.gpu-raw.jsonl"

    def heartbeat() -> None:
        while not stopped.wait(0.2):
            owner.heartbeat()
            if worker_pids and not cooldown.is_set() and time.monotonic() > timeout_at:
                try:
                    os.killpg(worker_pids.pop(), signal.SIGTERM)
                except ProcessLookupError:
                    pass

    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    try:
        with (journal_location / "wsl-samples.jsonl").open(
            "a", encoding="utf-8", buffering=1
        ) as journal:

            def record_sample(sample: ResourceSample) -> None:
                journal.write(
                    json.dumps(
                        {
                            "sampled_at_ms": time.time_ns() // 1_000_000,
                            "sample": asdict(sample),
                        }
                    )
                    + "\n"
                )
                if NAME in AGENTIC_CAMPAIGNS:
                    owner.check()

            resources = guarded_process(
                [
                    sys.executable,
                    "-m",
                    "scripts.run_guarded_beaver_dw",
                    "worker",
                    str(index),
                    str(result_path),
                ],
                cwd=ROOT,
                environment={**frozen_environment(child), "TEXT2SQL_DW_CAMPAIGN": NAME},
                base_url=URL,
                stop_path=location / "guard.resource-stop.json",
                limits=PROFILE.limits,
                cooldown_seconds=PROFILE.cooldown_seconds,
                on_spawn=worker_pids.append,
                on_cooldown=lambda _: cooldown.set(),
                on_sample=record_sample,
                gpu_monitor=gpu_monitor,
            )
    finally:
        stopped.set()
        thread.join()
        if journal_location != location:
            for path in journal_location.glob("*.jsonl"):
                shutil.copyfile(path, location / path.name)
    owner.check()
    return dict(read(result_path), resources=resources, wall_seconds=time.monotonic() - began)


def run(through: int | None = None) -> None:
    with workload_lease(DIRECTORY / "campaign.lock"):
        old = read(STATE)
        if old["phase"] not in {"READY", "PAUSED"}:
            raise ValueError(f"Cannot start from {old['phase']}")
        plan = read(PLAN)
        completed = verify_run(plan)
        if completed != old["completed"]:
            raise ValueError("State and checkpoint coverage disagree")
        target = plan.get("target", 121)
        if WAREHOUSE_ARM:
            if through is None:
                through = completed + 1
            if not completed < through <= target:
                raise ValueError("Select a future checkpoint through the planned total")
            if NAME in EVIDENCE_CAMPAIGNS and through > DIAGNOSTIC_TARGET:
                verify_diagnostic_gate(completed, plan)
            elif completed == 0 and through != 1 and NAME not in EVIDENCE_CAMPAIGNS:
                raise ValueError("A new native campaign must finish one guarded pilot first")
            if NAME in DIAGNOSTIC_AGENTIC_CAMPAIGNS and through > 1:
                if old.get("boot") != boot_id() or not PILOT_SCORES.is_file():
                    raise ValueError("Diagnostic continuation needs a clean same-boot pilot")
            if NAME in PAIRED_CAMPAIGNS and completed:
                if not PILOT_SCORES.is_file():
                    raise ValueError("Paired continuation requires the scored pilot")
                if old.get("boot") != boot_id() and through != completed + 1:
                    raise ValueError("Run one guarded case before continuing in this boot")
                diagnostic_size = len(paired_cohort())
                if through > diagnostic_size:
                    if completed < diagnostic_size:
                        raise ValueError("Finish and score the paired cohort first")
                    if not enterprise_paired_result(plan)["passed"]:
                        raise ValueError("Enterprise v2 paired quality gate did not pass")
            if (
                NAME in R12_CONTINUATIONS
                and old.get("boot") != boot_id()
                and through != completed + 1
            ):
                raise ValueError("Run one guarded case before continuing in this boot")
            target = through
        check_stale()
        child = ExperimentPlan.model_validate(plan["child"])
        environment = frozen_environment(child)
        sequence = SimpleNamespace(
            name=NAME,
            spider=child,
            profile=PROFILE.name,
            server_port=11435,
            backend_port=11436,
            models_dir=str(MODEL_MANIFEST.parents[4]),
            benchmarks=(child,),
            startup_recovery=NAME == ADJACENT_STARTUP,
        )
        case_ids = [row["case_id"] for row in read(QUESTIONS)]
        PAUSE.unlink(missing_ok=True)

        def pause(*_: object) -> None:
            PAUSE.touch()

        def save(phase: str, **extra: Any) -> None:
            atomic_json(
                STATE,
                {
                    "phase": phase,
                    "completed": completed,
                    "total": 121,
                    "target": target,
                    "boot": boot_id(),
                    "pid": os.getpid(),
                    **extra,
                },
            )

        signal.signal(signal.SIGTERM, pause)
        signal.signal(signal.SIGINT, pause)
        save("PREFLIGHT")
        with (
            ExitStack() as stack,
            (DIRECTORY / "owned-server.log").open("a", buffering=1) as log,
        ):
            owner = OwnedServer(sequence, log)
            try:
                if WAREHOUSE_ARM:
                    stack.enter_context(mysql_instance(LOCAL, DIRECTORY / "run-mysql.log"))
                    live_catalog = inspect_mysql(warehouse_client())
                    if live_catalog.catalog_hash != plan["catalog_hash"]:
                        raise ValueError("Live MySQL catalog differs from the frozen snapshot")
                try:
                    with WindowsHostMonitor() as host, GpuMonitor() as gpu:
                        sample = observe_resources(host, gpu)
                        atomic_json(DIRECTORY / "idle.json", asdict(sample))
                        if reason := unsafe_reason(sample, PROFILE.limits):
                            raise ValueError(reason)
                except Exception as exc:
                    atomic_json(DIRECTORY / "preflight.resource-stop.json", {"reason": str(exc)})
                    raise
                owner.start()
                try:
                    owner.wait_ready()
                    with OllamaProvider(
                        Settings(_env_file=None, **environment_overrides(environment))
                    ) as provider:
                        models = provider.list_models()
                        if not any(m.get("digest") == plan["model_digest"] for m in models):
                            raise ValueError("Backend Qwen identity mismatch")
                        identity = {"version": provider.version(), "model": plan["model_digest"]}
                        recovery = plan.get("recovery")
                        if recovery and identity != recovery["backend"]:
                            raise ValueError("Backend differs from the stopped campaign")
                        backend_path = DIRECTORY / "backend.json"
                        if backend_path.exists() and identity != read(backend_path):
                            raise ValueError("Ollama version changed since first pilot")
                        atomic_json(backend_path, identity)
                    pilot = True
                    for index in range(completed, target):
                        if PAUSE.exists():
                            break
                        owner.check()
                        case_id = case_ids[index]
                        save("RUNNING", case_id=case_id, pilot=pilot)
                        case = guarded_case(child, owner, index, DIRECTORY / "cases" / case_id)
                        if case["case_id"] != case_id:
                            raise ValueError("Worker returned a different case ID")
                        with PREDICTIONS.open("a", encoding="utf-8") as stream:
                            stream.write(json.dumps(case, ensure_ascii=False) + "\n")
                            stream.flush()
                            os.fsync(stream.fileno())
                        completed += 1
                        print(f"{case_id} {case['status']} {completed}/121", flush=True)
                        if case["requests"] and not case["residency"]:
                            raise ValueError(
                                "Actual model residency differs from the planned offload"
                            )
                        if pilot:
                            if not case["model_usage"]["calls"] or not case["residency"]:
                                raise ValueError("Guarded pilot lacked a completed model response")
                            if (
                                NAME in {EVIDENCE_TEXT_CAMPAIGN, *AGENTIC_CAMPAIGNS}
                                and not case["attempts"]
                            ):
                                raise ValueError("Guarded pilot lacked a decoded SQL text response")
                            pilot = False
                            save("PILOT_PASS", case_id=case_id)
                finally:
                    owner.close()
                    stack.close()
            except BaseException as exc:
                phase = (
                    "RESOURCE_STOP" if list(DIRECTORY.rglob("*.resource-stop.json")) else "FAILED"
                )
                save(phase, reason=str(exc))
                raise
        if NAME in AGENTIC_CAMPAIGNS and completed == 1:
            save("PILOT_SCORING")
            try:
                if verify_run(plan) != 1:
                    raise ValueError("Agentic pilot checkpoint mismatch")
                audit_pilot(PREDICTIONS, PILOT_SCORES)
            except Exception as exc:
                save("PILOT_SCORING_FAILED", reason=str(exc))
                raise
            save("PAUSED")
        elif NAME in DIAGNOSTIC_AGENTIC_CAMPAIGNS and completed == PLAN_TARGET:
            save("DIAGNOSTIC_SCORING")
            try:
                verify_run(plan)
                audit_pilot(PREDICTIONS, DIAGNOSTIC_SCORES, count=completed)
            except Exception as exc:
                save("DIAGNOSTIC_SCORING_FAILED", reason=str(exc))
                raise
            save("DIAGNOSTIC_COMPLETE")
        elif NAME in PAIRED_CAMPAIGNS and completed == len(paired_cohort()):
            save("DIAGNOSTIC_SCORING")
            try:
                verify_run(plan)
                predictions = diagnostic_predictions(plan)
                audit_pilot(predictions, DIAGNOSTIC_SCORES, count=completed)
                gate = enterprise_paired_result(plan)
                atomic_json(PAIRED_GATE, gate)
            except Exception as exc:
                save("DIAGNOSTIC_SCORING_FAILED", reason=str(exc))
                raise
            save("PAUSED" if gate["passed"] else "QUALITY_STOP")
        elif completed == 121:
            save("PREDICTIONS_COMPLETE")
            finish_scoring()
            save("COMPLETE")
        elif NAME in EVIDENCE_CAMPAIGNS and completed == DIAGNOSTIC_TARGET:
            save("DIAGNOSTIC_SCORING")
            try:
                score_diagnostic()
            finally:
                save("PAUSED")
        else:
            save("PHASE_COMPLETE" if completed == target and not WAREHOUSE_ARM else "PAUSED")


def diagnostic_predictions(plan: dict[str, Any]) -> Path:
    if NAME != ADJACENT_STARTUP:
        return PREDICTIONS
    count = len(paired_cohort())
    prefix = (STARTUP_SOURCE / PREDICTIONS.name).read_bytes()
    local = PREDICTIONS.read_bytes().splitlines(keepends=True)
    expected = prefix + b"".join(local[: count - plan["recovery"]["completed"]])
    path = DIRECTORY / "composite-diagnostic-predictions.jsonl"
    if path.exists():
        if path.read_bytes() != expected:
            raise ValueError("Composite diagnostic prefix changed")
    else:
        atomic_text(path, expected.decode("utf-8"))
    return path


def enterprise_paired_result(plan: dict[str, Any]) -> dict[str, Any]:
    baseline = read(R12_SCORES)
    candidate = read(DIAGNOSTIC_SCORES)
    cohort = paired_cohort()
    prefix = b"".join(
        diagnostic_predictions(plan).read_bytes().splitlines(keepends=True)[: len(cohort)]
    )
    records = candidate["results"]
    if (
        tuple(row["case_id"] for row in records) != cohort
        or candidate["prediction_sha256"] != hashlib.sha256(prefix).hexdigest()
        or candidate["cohort_manifest_sha256"] != plan["questions_sha256"]
        or candidate["reference_self_matches"] != len(cohort)
        or any(
            candidate[key] != baseline[key]
            for key in (
                "catalog",
                "snapshot_id",
                "epoch_utc",
                "protocol",
                "reference_sha256",
            )
        )
    ):
        raise ValueError("Paired score provenance or coverage mismatch")
    previous = {row["case_id"]: row for row in baseline["results"]}
    executable = {"match", "mismatch"}
    cases = []
    for row in records:
        prior = previous[row["case_id"]]
        if row["reference"] != prior["reference"]:
            raise ValueError(f"Reference changed for {row['case_id']}")
        cases.append({"case_id": row["case_id"], "r12": prior["outcome"], "v2": row["outcome"]})
    gains = [row["case_id"] for row in cases if row["v2"] == "match" and row["r12"] != "match"]
    losses = [row["case_id"] for row in cases if row["r12"] == "match" and row["v2"] != "match"]
    rescued = [
        row["case_id"] for row in cases if row["v2"] in executable and row["r12"] not in executable
    ]
    executable_losses = [
        row["case_id"] for row in cases if row["r12"] in executable and row["v2"] not in executable
    ]
    passed = (
        len(gains) >= 3 and not losses and len(rescued) >= len(executable_losses)
        if NAME in ADJACENT_CAMPAIGNS
        else len(rescued) >= 2 and bool(gains) and not losses
    )
    return {
        "passed": passed,
        "strict_gains": gains,
        "strict_losses": losses,
        "executable_rescues": rescued,
        "executable_losses": executable_losses,
        "cases": cases,
        "baseline_sha256": plan["paired_baseline_sha256"],
        "scores_sha256": digest(DIAGNOSTIC_SCORES),
    }


def audit_pilot(predictions: Path, output: Path, *, count: int = 1) -> None:
    from scripts.audit_mysql_dw import audit

    if output.exists():
        raise ValueError("Pilot score artifact already exists")
    audit(
        LOCAL,
        predictions,
        output,
        epoch=WAREHOUSE_EPOCH,
        native=True,
        baseline_scores=None,
        diagnostic_prefix=count,
        cohort_manifest=QUESTIONS,
    )
    results = read(output)
    if results["reference_self_matches"] != count:
        raise ValueError("Pilot reference must run twice with identical results")
    if output != PILOT_REFERENCE:
        expected = [row["reference"] for row in read(PILOT_REFERENCE)["results"][:count]]
        if [row["reference"] for row in results["results"]] != expected:
            raise ValueError("Reference results changed between preflight and scoring")


def score_diagnostic() -> None:
    from scripts.audit_mysql_dw import audit

    if verify_run(read(PLAN)) != DIAGNOSTIC_TARGET:
        raise ValueError("Require an exact clean diagnostic checkpoint")
    if DIAGNOSTIC_SCORES.exists():
        raise ValueError("Diagnostic scores already exist")
    audit(
        LOCAL,
        PREDICTIONS,
        DIAGNOSTIC_SCORES,
        epoch=WAREHOUSE_EPOCH,
        native=True,
        baseline_scores=None,
        diagnostic_prefix=DIAGNOSTIC_TARGET,
        cohort_manifest=QUESTIONS,
    )


def verify_diagnostic_gate(completed: int, plan: dict[str, Any]) -> None:
    if completed < DIAGNOSTIC_TARGET or not DIAGNOSTIC_SCORES.exists():
        raise ValueError("Score the checkpointed 40-case diagnostic before extending")
    result = read(DIAGNOSTIC_SCORES)
    prefix = b"".join(PREDICTIONS.read_bytes().splitlines(keepends=True)[:DIAGNOSTIC_TARGET])
    records = result["results"]
    expected_ids = [row["case_id"] for row in read(QUESTIONS)[:DIAGNOSTIC_TARGET]]
    matches = sum(row["outcome"] == "match" for row in records)
    if (
        [row["case_id"] for row in records] != expected_ids
        or not all(row.get("reference_self_match") is True for row in records)
        or result["prediction_sha256"] != hashlib.sha256(prefix).hexdigest()
        or result["cohort_manifest_sha256"] != plan["questions_sha256"]
        or result["snapshot_id"] != plan["mysql_dump_sha256"]
        or result["arm"] != "native-evidence"
        or result["epoch_utc"] != WAREHOUSE_EPOCH
        or result["reference_self_matches"] != DIAGNOSTIC_TARGET
        or result["counts"].get("match", 0) != matches
        or matches < DIAGNOSTIC_MATCHES
    ):
        raise ValueError("Diagnostic must have 17/40 strict EX on the frozen cohort to extend")


def finish_scoring() -> None:
    plan = read(PLAN)
    if verify_run(plan) != 121:
        raise ValueError("Complete prediction coverage required for final scoring")
    predictions = PREDICTIONS
    if recovery := plan.get("recovery"):
        predictions = DIRECTORY / "composite-predictions.jsonl"
        ids = [case["case_id"] for case in read(QUESTIONS)]
        sources = recovery.get(
            "sources", [{"name": recovery["name"], "completed": recovery["completed"]}]
        )
        sources = [*sources, {"name": NAME, "completed": len(ids) - recovery["completed"]}]
        offset = 0
        origins = {}
        source_hashes = {}
        parts = []
        for source in sources:
            path = DIRECTORY.parent / source["name"] / PREDICTIONS.name
            end = offset + source["completed"]
            if prediction_prefix(path, ids[offset:end]) != source["completed"]:
                raise ValueError("Composite source coverage disagrees with its case origins")
            origins.update(dict.fromkeys(ids[offset:end], source["name"]))
            source_hashes[str(path)] = digest(path)
            parts.append(path.read_text(encoding="utf-8"))
            offset = end
        if offset != len(ids):
            raise ValueError("Composite does not cover the full cohort")
        atomic_text(predictions, "".join(parts))
        atomic_json(
            DIRECTORY / "prediction-origins.json",
            {
                "sources": source_hashes,
                "composite_sha256": digest(predictions),
                "cases": origins,
            },
        )
    if WAREHOUSE_ARM:
        from scripts.audit_mysql_dw import audit

        output = DIRECTORY / "scores.json"
        if output.exists():
            raise ValueError("Native scores already exist")
        audit(
            LOCAL,
            predictions,
            output,
            epoch=WAREHOUSE_EPOCH,
            native=True,
            baseline_scores=None,
            cohort_manifest=QUESTIONS if NAME in EVIDENCE_INPUT_CAMPAIGNS else None,
        )
        return
    with mysql_instance(LOCAL, DIRECTORY / "scoring-mysql.log"):
        score(REFERENCE, predictions, DIRECTORY / "scores.json")


def environment_overrides(environment: dict[str, str]) -> dict[str, str]:
    aliases = {field.alias for field in Settings.model_fields.values()}
    return {key: value for key, value in environment.items() if key in aliases}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    preparation = commands.add_parser("prepare")
    if NAME in EVIDENCE_INPUT_CAMPAIGNS:
        preparation.add_argument("--evidence", type=Path, required=True)
    if NAME in AGENTIC_CAMPAIGNS:
        preparation.add_argument("--pilot-case-id", required=True)
        preparation.add_argument("--value-index", type=Path, default=None)
    if NAME in EVIDENCE_CAMPAIGNS:
        commands.add_parser("score-diagnostic")
    for name in ("status", "pause", "score"):
        commands.add_parser(name)
    start = commands.add_parser("run")
    start.add_argument(
        f"--clock-confirmed-{PROFILE.limits.maximum_gpu_clock_mhz}",
        action="store_true",
        required=True,
    )
    if WAREHOUSE_ARM:
        start.add_argument("--through", type=int)
    case = commands.add_parser("worker")
    case.add_argument("index", type=int)
    case.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.command == "worker":
        worker(args.index, args.output)
    elif args.command == "prepare":
        prepare(
            getattr(args, "evidence", None),
            getattr(args, "pilot_case_id", None),
            getattr(args, "value_index", None),
        )
    elif args.command == "run":
        run(getattr(args, "through", None))
    elif args.command == "score-diagnostic":
        with workload_lease(DIRECTORY / "campaign.lock"):
            if read(STATE)["phase"] != "PAUSED":
                raise ValueError("Diagnostic scoring requires a clean PAUSED boundary")
            score_diagnostic()
    elif args.command == "score":
        with workload_lease(DIRECTORY / "campaign.lock"):
            finish_scoring()
            atomic_json(STATE, {"phase": "COMPLETE", "completed": 121, "total": 121})
    elif args.command == "pause":
        if read(STATE)["phase"] not in {"PREFLIGHT", "RUNNING", "PILOT_PASS"}:
            raise ValueError("No running campaign to pause")
        PAUSE.touch()
    else:
        print(STATE.read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
