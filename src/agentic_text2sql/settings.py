"""Central, relocatable settings for local execution."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def discover_project_root() -> Path:
    """Resolve the repository root without depending on the current directory."""
    return Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Environment-overridable paths and local provider configuration."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    project_root: Path = Field(default_factory=discover_project_root, alias="PROJECT_ROOT")
    data_dir: Path | None = Field(default=None, alias="TEXT2SQL_DATA_DIR")
    artifact_dir: Path | None = Field(default=None, alias="TEXT2SQL_ARTIFACT_DIR")
    ollama_base_url: str = Field(default="http://127.0.0.1:11434", alias="OLLAMA_BASE_URL")
    ollama_model: str = Field(default="qwen3:14b-q4_K_M", alias="TEXT2SQL_OLLAMA_MODEL")
    ollama_num_gpu: int | None = Field(default=None, alias="TEXT2SQL_OLLAMA_NUM_GPU", ge=0, le=64)
    ollama_num_batch: int = Field(default=64, alias="TEXT2SQL_OLLAMA_NUM_BATCH", ge=1, le=256)
    ollama_num_thread: int = Field(default=8, alias="TEXT2SQL_OLLAMA_NUM_THREAD", ge=1, le=32)
    gpu_execution_profile: (
        Literal[
            "qwen14b-gpu300-f16-b16",
            "qwen14b-hybrid600-g8-b8",
            "qwen14b-hybrid450-g8-b8",
            "qwen14b-hybrid450-g8-b8-dw450s",
            "qwen14b-hybrid450-g8-b8-agentic",
            "qwen14b-hybrid600-g8-b8-agentic",
            "qwen14b-hybrid400-g8-b8-agentic",
            "qwen14b-hybrid500-g8-b8-agentic",
            "qwen14b-hybrid700-g4-b8-agentic",
        ]
        | None
    ) = Field(default=None, alias="TEXT2SQL_GPU_EXECUTION_PROFILE")
    monitor_windows_host: bool = Field(default=False, alias="TEXT2SQL_MONITOR_WINDOWS_HOST")
    pipeline_mode: Literal["p6", "a1"] = Field(default="p6", alias="TEXT2SQL_PIPELINE_MODE")
    critic_mode: Literal["off", "shadow", "repair"] = Field(
        default="off", alias="TEXT2SQL_CRITIC_MODE"
    )
    generation_format: Literal["json", "sql_text"] = Field(
        default="json", alias="TEXT2SQL_GENERATION_FORMAT"
    )
    generation_model_digest: str | None = Field(
        default=None, alias="TEXT2SQL_GENERATION_MODEL_DIGEST", pattern=r"^[0-9a-f]{64}$"
    )
    a1_max_requests: int = Field(default=3, alias="TEXT2SQL_A1_MAX_REQUESTS", ge=1, le=3)
    input_token_budget: int = Field(
        default=2800, alias="TEXT2SQL_INPUT_TOKEN_BUDGET", ge=256, le=2800
    )
    output_token_budget: int = Field(
        default=768, alias="TEXT2SQL_OUTPUT_TOKEN_BUDGET", ge=64, le=2048
    )
    guarded_run: bool = Field(default=False, alias="TEXT2SQL_GUARDED_RUN")
    critic_shadow_sample_rate: float = Field(
        default=0, alias="TEXT2SQL_CRITIC_SHADOW_SAMPLE_RATE", ge=0, le=1
    )
    repair_feedback_mode: Literal["grounded", "generic"] = Field(
        default="grounded", alias="TEXT2SQL_REPAIR_FEEDBACK_MODE"
    )
    compute_policy: Literal["legacy", "obligation"] = Field(
        default="legacy", alias="TEXT2SQL_COMPUTE_POLICY"
    )
    deterministic_repair: bool = Field(default=False, alias="TEXT2SQL_DETERMINISTIC_REPAIR")
    recover_empty_relations: bool = Field(default=False, alias="TEXT2SQL_RECOVER_EMPTY_RELATIONS")
    resolve_derived_columns: bool = Field(default=False, alias="TEXT2SQL_RESOLVE_DERIVED_COLUMNS")
    bounded_output_contracts: bool = Field(default=False, alias="TEXT2SQL_BOUNDED_OUTPUT_CONTRACTS")
    owner_repair_feedback: bool = Field(default=False, alias="TEXT2SQL_OWNER_REPAIR_FEEDBACK")
    repairability_routing: bool = Field(default=True, alias="TEXT2SQL_REPAIRABILITY_ROUTING")
    ollama_seed: int = Field(default=42, alias="TEXT2SQL_OLLAMA_SEED", ge=0)
    request_timeout_seconds: float = Field(
        default=120.0, alias="TEXT2SQL_REQUEST_TIMEOUT_SECONDS", gt=0
    )
    run_deadline_seconds: float = Field(
        default=120.0, alias="TEXT2SQL_RUN_DEADLINE_SECONDS", ge=30, le=1800
    )
    agentic_mode: bool = Field(default=False, alias="TEXT2SQL_AGENTIC_MODE")
    agentic_max_requests: int = Field(
        default=12, alias="TEXT2SQL_AGENTIC_MAX_REQUESTS", ge=1, le=32
    )
    agentic_probe_rounds: int = Field(default=2, alias="TEXT2SQL_AGENTIC_PROBE_ROUNDS", ge=0, le=4)
    agentic_num_candidates: int = Field(
        default=3, alias="TEXT2SQL_AGENTIC_NUM_CANDIDATES", ge=1, le=7
    )
    agentic_input_token_budget: int = Field(
        default=2300, alias="TEXT2SQL_AGENTIC_INPUT_TOKEN_BUDGET", ge=256, le=2800
    )
    agentic_output_token_budget: int = Field(
        default=1536, alias="TEXT2SQL_AGENTIC_OUTPUT_TOKEN_BUDGET", ge=256, le=2048
    )
    agentic_candidate_temperature: float = Field(
        default=0.35, alias="TEXT2SQL_AGENTIC_CANDIDATE_TEMPERATURE", ge=0.0, le=1.0
    )
    agentic_case_deadline_seconds: float = Field(
        default=900.0, alias="TEXT2SQL_AGENTIC_CASE_DEADLINE_SECONDS", ge=30, le=3600
    )
    agentic_keep_alive: str = Field(default="5m", alias="TEXT2SQL_AGENTIC_KEEP_ALIVE")
    agentic_soft_deadline_reserve_seconds: float = Field(
        default=60.0, alias="TEXT2SQL_AGENTIC_SOFT_DEADLINE_RESERVE_SECONDS", ge=5, le=300
    )
    agentic_use_explain_guard: bool = Field(
        default=True, alias="TEXT2SQL_AGENTIC_USE_EXPLAIN_GUARD"
    )
    agentic_pairwise_selection: bool = Field(
        default=True, alias="TEXT2SQL_AGENTIC_PAIRWISE_SELECTION"
    )
    agentic_step_trace_path: Path | None = Field(
        default=None, alias="TEXT2SQL_AGENTIC_STEP_TRACE_PATH"
    )
    agentic_intent_shadow: bool = Field(default=False, alias="TEXT2SQL_AGENTIC_INTENT_SHADOW")
    agentic_adjacent_schema: bool = Field(default=False, alias="TEXT2SQL_AGENTIC_ADJACENT_SCHEMA")
    agentic_value_index_path: Path | None = Field(
        default=None, alias="TEXT2SQL_AGENTIC_VALUE_INDEX_PATH"
    )
    agentic_atlas_path: Path | None = Field(default=None, alias="TEXT2SQL_AGENTIC_ATLAS_PATH")

    @model_validator(mode="after")
    def bound_context(self) -> Settings:
        approved_gpu = self.gpu_execution_profile == "qwen14b-gpu300-f16-b16"
        dw_profile = self.gpu_execution_profile == "qwen14b-hybrid450-g8-b8-dw450s"
        agentic_profile = self.gpu_execution_profile in {
            "qwen14b-hybrid450-g8-b8-agentic",
            "qwen14b-hybrid600-g8-b8-agentic",
            "qwen14b-hybrid400-g8-b8-agentic",
            "qwen14b-hybrid500-g8-b8-agentic",
            "qwen14b-hybrid700-g4-b8-agentic",
        }
        approved_hybrid = agentic_profile or self.gpu_execution_profile in {
            "qwen14b-hybrid600-g8-b8",
            "qwen14b-hybrid450-g8-b8",
            "qwen14b-hybrid450-g8-b8-dw450s",
        }
        if self.run_deadline_seconds > 900 and not agentic_profile:
            raise ValueError("Case deadlines above 900 seconds require the agentic hybrid profile")
        if approved_gpu and (
            self.ollama_num_gpu != 41
            or self.ollama_num_batch != 16
            or self.ollama_num_thread != 8
            or self.run_deadline_seconds != 900
            or self.request_timeout_seconds != 300
        ):
            raise ValueError("GPU300 settings must match the approved execution profile")
        expected_deadline = 1800 if agentic_profile else 900
        expected_request = 600 if agentic_profile else (450 if dw_profile else 300)
        expected_layers = (
            4 if self.gpu_execution_profile == "qwen14b-hybrid700-g4-b8-agentic" else 8
        )
        if approved_hybrid and (
            self.ollama_num_gpu != expected_layers
            or not self.monitor_windows_host
            or self.ollama_model != "qwen3:14b-q4_K_M"
            or self.ollama_num_batch != 8
            or self.ollama_num_thread != 8
            or self.run_deadline_seconds != expected_deadline
            or self.request_timeout_seconds != expected_request
        ):
            raise ValueError("Hybrid settings must match the bounded calibration candidate")
        if (
            self.run_deadline_seconds > 180
            and self.ollama_num_gpu != 0
            and not (approved_gpu or approved_hybrid)
        ):
            raise ValueError("Deadlines above 180 seconds require explicit CPU-only offload")
        if self.input_token_budget + self.output_token_budget + 256 > 4096:
            raise ValueError("Input/output budgets must reserve 256 tokens in the 4096 context")
        if self.agentic_input_token_budget + self.agentic_output_token_budget + 256 > 4096:
            raise ValueError(
                "Agentic input/output budgets must reserve 256 tokens in the 4096 context"
            )
        return self

    @field_validator("ollama_base_url")
    @classmethod
    def normalize_ollama_url(cls, value: str) -> str:
        normalized = value.strip().rstrip("/")
        if not normalized.startswith(("http://", "https://")):
            normalized = f"http://{normalized}"
        return normalized

    @property
    def resolved_data_dir(self) -> Path:
        return (self.data_dir or self.project_root / "data").resolve()

    @property
    def resolved_artifact_dir(self) -> Path:
        return (self.artifact_dir or self.resolved_data_dir / "artifacts").resolve()
