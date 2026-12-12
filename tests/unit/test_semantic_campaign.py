from __future__ import annotations

import json

import pytest

from agentic_text2sql_eval.spider_release import sha256_file
from scripts import run_guarded_semantic as campaign


def frozen(tmp_path, monkeypatch):
    monkeypatch.setattr(campaign, "DIRECTORY", tmp_path)
    monkeypatch.setattr(campaign, "PLAN", tmp_path / "plan.json")
    monkeypatch.setattr(campaign, "fingerprint", lambda: {"head": "fixed", "sha256": "fixed"})
    inp = tmp_path / "inputs.json"
    inp.write_text("[]")
    p = tmp_path / "plan.json"
    p.write_text(
        json.dumps({"source": campaign.fingerprint(), "protected": {str(inp): sha256_file(inp)}})
    )
    (tmp_path / "plan.sha256").write_text(sha256_file(p))
    return inp, p


def test_resource_latch_blocks_even_valid_frozen_campaign(tmp_path, monkeypatch):
    frozen(tmp_path, monkeypatch)
    campaign.checked_plan()
    (tmp_path / "worker.resource-stop.json").write_text('{"reason":"power breach"}')
    with pytest.raises(ValueError, match="no resume"):
        campaign.checked_plan()


def test_plan_and_checkpoint_input_tampering_cannot_resume(tmp_path, monkeypatch):
    inp, p = frozen(tmp_path, monkeypatch)
    inp.write_text('["changed"]')
    with pytest.raises(ValueError, match="input changed"):
        campaign.checked_plan()
    inp.write_text("[]")
    p.write_text("{}")
    with pytest.raises(ValueError, match="plan changed"):
        campaign.checked_plan()


def test_source_change_requires_new_revision(tmp_path, monkeypatch):
    frozen(tmp_path, monkeypatch)
    monkeypatch.setattr(campaign, "fingerprint", lambda: {"head": "moved", "sha256": "changed"})
    with pytest.raises(ValueError, match="Source/config/HEAD changed"):
        campaign.checked_plan()


def test_worker_cannot_call_model_outside_guard(monkeypatch):
    monkeypatch.delenv("TEXT2SQL_GUARDED_RUN", raising=False)
    with pytest.raises(ValueError, match="guarded wrapper"):
        campaign.worker(0)
