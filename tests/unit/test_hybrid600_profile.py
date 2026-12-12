from __future__ import annotations

import json

import httpx
import pytest
from pydantic import ValidationError

from agentic_text2sql.adapters.llm.ollama_provider import OllamaProvider
from agentic_text2sql.contracts.sql import SqlCandidate
from agentic_text2sql.hardware import PROFILES, HardwareProfile, ProfileName
from agentic_text2sql.settings import Settings


@pytest.mark.parametrize(
    ("name", "clock"),
    [(ProfileName.QWEN_HYBRID600_G8_B8, 600), (ProfileName.QWEN_HYBRID450_G8_B8, 450)],
)
def test_candidate_emits_partial_offload_and_unchanged_request_budgets(
    name: ProfileName,
    clock: int,
) -> None:
    profile = PROFILES[name]
    settings = Settings(_env_file=None, **profile.ollama_environment(), TEXT2SQL_GUARDED_RUN=True)

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["options"] == {
            "temperature": 0,
            "num_ctx": 4096,
            "num_predict": 768,
            "num_gpu": 8,
            "num_thread": 8,
            "num_batch": 8,
            "seed": 42,
        }
        assert body["keep_alive"] == 0
        assert request.extensions["timeout"]["read"] == 300
        return httpx.Response(
            200, json={"message": {"content": '{"sql":"SELECT 1","confidence":1}'}}
        )

    with httpx.Client(transport=httpx.MockTransport(respond), base_url="http://fixture") as client:
        assert (
            OllamaProvider(settings, client=client)
            .generate_structured(prompt="fixture", response_model=SqlCandidate)
            .sql
            == "SELECT 1"
        )
    assert profile.limits.maximum_gpu_clock_mhz == clock
    assert profile.limits.maximum_gpu_power_w == 70
    assert profile.run_deadline_seconds == 900 and profile.cooldown_seconds == 60
    assert settings.pipeline_mode == "p6" and not settings.bounded_output_contracts
    assert settings.monitor_windows_host


def test_hybrid450_cannot_accept_previous_clocks_or_raise_power() -> None:
    profile = PROFILES[ProfileName.QWEN_HYBRID450_G8_B8]
    for limit in ({"maximum_gpu_clock_mhz": 600}, {"maximum_gpu_power_w": 71}):
        body = profile.model_dump(mode="json")
        body["limits"].update(limit)
        with pytest.raises(ValidationError):
            HardwareProfile.model_validate(body)


def test_enterprise_pilot_binds_four_gpu_layers_and_preserves_power_stop() -> None:
    profile = PROFILES[ProfileName.QWEN_HYBRID700_G4_B8_AGENTIC]
    settings = Settings(_env_file=None, **profile.ollama_environment())
    assert settings.ollama_num_gpu == 4
    assert settings.ollama_num_thread == settings.ollama_num_batch == 8
    assert profile.limits.maximum_gpu_clock_mhz == 700
    assert profile.limits.maximum_gpu_power_w == 70
    assert profile.cooldown_seconds == 60

    body = profile.model_dump(mode="json")
    body["limits"]["maximum_gpu_power_w"] = 71
    with pytest.raises(ValidationError):
        HardwareProfile.model_validate(body)

    environment = profile.ollama_environment()
    environment["TEXT2SQL_OLLAMA_NUM_GPU"] = "8"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **environment)


@pytest.mark.parametrize(
    "change",
    [
        {"ollama_num_gpu": 0},
        {"ollama_num_gpu": 41},
        {"prompt_batch_tokens": 64},
        {"cpu_cores": 16},
        {"flash_attention": True},
        {"kv_cache_type": "q8_0"},
        {"cooldown_seconds": 59},
        {"keep_alive": "5m"},
        {"limits": {"maximum_gpu_clock_mhz": 700}},
        {"limits": {"maximum_gpu_clock_mhz": 600, "maximum_gpu_power_w": 71}},
    ],
)
def test_candidate_cannot_license_full_offload_or_weaker_guard(change: dict[str, object]) -> None:
    body = PROFILES[ProfileName.QWEN_HYBRID600_G8_B8].model_dump(mode="json")
    body.update(change)
    with pytest.raises(ValidationError):
        HardwareProfile.model_validate(body)


@pytest.mark.parametrize(
    "change",
    [
        {"TEXT2SQL_OLLAMA_NUM_GPU": 41},
        {"TEXT2SQL_OLLAMA_NUM_BATCH": 64},
        {"TEXT2SQL_OLLAMA_NUM_THREAD": 16},
        {"TEXT2SQL_REQUEST_TIMEOUT_SECONDS": 301},
        {"TEXT2SQL_MONITOR_WINDOWS_HOST": False},
        {"TEXT2SQL_OLLAMA_MODEL": "unapproved-model"},
    ],
)
def test_runtime_candidate_tag_is_not_a_blanket_bypass(change: dict[str, object]) -> None:
    body: dict[str, object] = dict(PROFILES[ProfileName.QWEN_HYBRID600_G8_B8].ollama_environment())
    body.update(change)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **body)
