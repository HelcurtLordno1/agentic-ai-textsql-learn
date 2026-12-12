from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentic_text2sql_eval import saved_sql_intervention as experiment


def test_final_boundary_confusion_preserves_undefined_precision() -> None:
    rows = [
        {"flagged": False, "c0_correct": False},
        {"flagged": False, "c0_correct": True},
    ]
    result = experiment.confusion(rows)
    assert result == {"N": 2, "TP": 0, "FP": 0, "FN": 1, "TN": 1, "precision": None, "recall": 0}
    rows.extend(
        [
            {"flagged": True, "c0_correct": False},
            {"flagged": True, "c0_correct": True},
        ]
    )
    result = experiment.confusion(rows)
    assert result["precision"] == result["recall"] == 0.5


def test_identity_rejects_history_runtime_input_and_source_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    protected = tmp_path / "historical.json"
    protected.write_text("untouched")
    runtime = tmp_path / "inputs.json"
    runtime.write_text("[]")
    source = {"head": "frozen-head", "files": {}, "sha256": "frozen-source"}
    monkeypatch.setattr(experiment, "source_identity", lambda *_: source)
    identity = {
        "source": source.copy(),
        "inputs": {str(protected): experiment.sha256_file(protected)},
        "runtime_inputs_sha256": experiment.sha256_file(runtime),
    }
    experiment.write_json(tmp_path / "identity.json", identity)
    experiment.verify_identity(tmp_path, tmp_path / "config.json", tmp_path)
    protected.write_text("changed")
    with pytest.raises(ValueError, match="Historical input changed"):
        experiment.verify_identity(tmp_path, tmp_path / "config.json", tmp_path)
    protected.write_text("untouched")
    runtime.write_text('["changed"]')
    with pytest.raises(ValueError, match="runtime inputs changed"):
        experiment.verify_identity(tmp_path, tmp_path / "config.json", tmp_path)
    runtime.write_text("[]")
    source["head"] = "moved-head"
    with pytest.raises(ValueError, match="Source/config/HEAD changed"):
        experiment.verify_identity(tmp_path, tmp_path / "config.json", tmp_path)


@pytest.mark.parametrize("change", [{"model_calls": True}, {"arm": "B"}])
def test_offline_cli_refuses_model_experiment_config(
    tmp_path: Path, change: dict[str, object]
) -> None:
    root = Path(__file__).resolve().parents[2]
    body = json.loads((root / "configs/experiments/mentor_semantic_r1.json").read_text())
    body.update(change)
    path = tmp_path / "experiment.json"
    experiment.write_json(path, body)
    with pytest.raises(ValueError, match="only model-free A"):
        experiment.load_config(path)
