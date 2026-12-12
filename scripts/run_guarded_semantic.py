"""Saved-SQL B adapter: guarded one-case checkpoints, tmux, durable pause/resume."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

from agentic_text2sql.adapters.llm.ollama_provider import OllamaProvider
from agentic_text2sql.gpu_monitor import GpuMonitor
from agentic_text2sql.hardware import PROFILES, ProfileName, unsafe_reason
from agentic_text2sql.layer4_validation.policy import SQLSafetyPolicy
from agentic_text2sql.layer4_validation.semantic_projection import (
    ProjectionInput,
    review_projection,
)
from agentic_text2sql.layer4_validation.semantic_requirements import (
    extract_requirements,
    licensed_projection,
    requirement_findings,
)
from agentic_text2sql.resource_guard import guarded_process, observe_resources, workload_lease
from agentic_text2sql.settings import Settings
from agentic_text2sql.windows_monitor import WindowsHostMonitor
from agentic_text2sql.workflow.budgets import RequestBudget
from agentic_text2sql_eval.runtime_checkpoint import atomic_json
from agentic_text2sql_eval.saved_sql_intervention import read_json, source_identity
from agentic_text2sql_eval.spider_release import sha256_file
from agentic_text2sql_eval.suite_control import boot_id, prediction_prefix
from scripts.tmux_benchmarks import OwnedServer
from scripts.tmux_experiment import ExperimentPlan, dotenv_hash

ROOT = Path(__file__).resolve().parents[1]
NAME = "mentor-b-hybrid600-r5-20261105"
DIRECTORY = ROOT / "data/artifacts/experiments" / NAME
PROFILE = PROFILES[ProfileName.QWEN_HYBRID600_G8_B8]
PLAN = DIRECTORY / "plan.json"
SESSION = NAME


def prepare():
    if DIRECTORY.exists():
        raise ValueError("Fresh campaign path required")
    a = ROOT / "data/artifacts/mentor-semantic-20261105/r2"
    rows = read_json(a / "inputs.json")
    labels = {r["id"]: r for r in read_json(a / "baseline-details.json")}
    historical = (
        ROOT.parent
        / "agentic_text_to_sql_continue_cpu300_proxyfix_20261025"
        / "data/artifacts/cpu-proxy-recovery-20261025"
    )
    attempts = {}
    protected = {
        str(p): sha256_file(p)
        for p in (
            a / "inputs.json",
            a / "baseline-details.json",
            a / "scored-details.json",
            a / "interventions.json",
            ROOT / "data/artifacts/mentor-audit-20261029/error_review.json",
        )
    }
    for suite in ("spider", "olist"):
        p = historical / f"composite-{suite}.jsonl"
        protected[str(p)] = sha256_file(p)
        for line in p.read_text().splitlines():
            row = json.loads(line)
            attempts[row["case_id"]] = row["result"]["assessment"]["actual_generation_requests"]
    diagnostic = []
    for suite in ("spider", "olist"):
        selected = []
        for correct, quota in ((False, 10), (True, 20)):
            pool = [
                r
                for r in rows
                if r["suite"] == suite and r["payload"] and labels[r["id"]]["c0_correct"] == correct
            ]
            pool.sort(key=lambda r: hashlib.sha256(("mentor-b-v1:" + r["id"]).encode()).hexdigest())
            selected.extend(pool[: min(quota, 20 - len(selected))])
        diagnostic.extend(selected)
    # Independent pilots first; both belong to diagnostic40 and full260.
    from itertools import zip_longest

    schedule = [
        item for pair in zip(diagnostic[:20], diagnostic[20:], strict=True) for item in pair
    ]
    remaining = [
        [r for r in rows if r not in schedule and r["suite"] == suite]
        for suite in ("spider", "olist")
    ]
    schedule += [item for pair in zip_longest(*remaining) for item in pair if item is not None]
    DIRECTORY.mkdir(parents=True)
    for row in schedule:
        row["historical_attempts"] = attempts[row["id"]]
    atomic_json(DIRECTORY / "inputs.json", schedule)
    protected[str(DIRECTORY / "inputs.json")] = sha256_file(DIRECTORY / "inputs.json")
    atomic_json(
        PLAN,
        {
            "name": NAME,
            "profile": PROFILE.name.value,
            "protected": protected,
            "diagnostic_ids": [r["id"] for r in schedule[:40]],
            "clock_confirmed": 600,
        },
    )
    plan = read_json(PLAN)
    # Exclude the mutable plan itself from the file fingerprint; hash its immutable payload.
    plan["source"] = source_identity(ROOT, PLAN)
    atomic_json(PLAN, plan)
    print("Prepared; source identity sealing required before launch")


def fingerprint():
    # source_identity includes the config argument: use stable inputs, not self-referential plan.
    return source_identity(ROOT, DIRECTORY / "inputs.json")


def seal():
    p = read_json(PLAN)
    p["source"] = fingerprint()
    atomic_json(PLAN, p)
    (DIRECTORY / "plan.sha256").write_text(sha256_file(PLAN))


def checked_plan():
    plan = read_json(PLAN)
    if sha256_file(PLAN) != (DIRECTORY / "plan.sha256").read_text():
        raise ValueError("Frozen plan changed")
    if plan["source"] != fingerprint():
        raise ValueError("Source/config/HEAD changed")
    for p, h in plan["protected"].items():
        if sha256_file(Path(p)) != h:
            raise ValueError("Protected input changed")
    if list(DIRECTORY.glob("*.resource-stop.json")):
        raise ValueError("Resource/sensor stop latched: no resume")
    return plan


def worker(index: int):
    if os.environ.get("TEXT2SQL_GUARDED_RUN") != "true":
        raise ValueError("Worker requires the continuously monitored guarded wrapper")
    plan = checked_plan()
    del plan
    row = read_json(DIRECTORY / "inputs.json")[index]
    result = {
        "case_id": row["id"],
        "source": "model",
        "sql": None,
        "requirements": None,
        "admitted": False,
        "attempts": [],
        "status": "UNKNOWN",
    }
    if row["payload"] and row["historical_attempts"] < 3:
        request = ProjectionInput.model_validate(row["payload"])
        budget = RequestBudget(
            max_requests=3,
            deadline_seconds=900,
            attempts=["historical"] * row["historical_attempts"],
        )
        settings = Settings(
            _env_file=None,
            **PROFILE.ollama_environment(),
            OLLAMA_BASE_URL="http://127.0.0.1:11435",
            TEXT2SQL_GUARDED_RUN=True,
        )
        started = time.monotonic()
        resident = []
        residency_stop = threading.Event()

        def residency():
            with httpx.Client(base_url=settings.ollama_base_url, timeout=2) as client:
                while not residency_stop.wait(0.5):
                    try:
                        payload = client.get("/api/ps").json()
                        resident.extend(payload.get("models", []))
                    except (httpx.HTTPError, ValueError):
                        pass

        observer = threading.Thread(target=residency, daemon=True)
        observer.start()
        with OllamaProvider(settings) as provider:
            try:
                requirements = extract_requirements(
                    request.question, request.catalog, provider, budget
                )
                result["requirements"] = requirements.model_dump(mode="json")
                result["findings"] = [
                    f.model_dump(mode="json")
                    for f in requirement_findings(
                        request.question, request.sql, request.catalog, requirements
                    )
                ]
                sql = licensed_projection(
                    request.question, request.sql, request.catalog, requirements
                )
                if (
                    sql
                    and SQLSafetyPolicy(resolve_derived_columns=True)
                    .evaluate(sql, request.catalog)
                    .allowed
                ):
                    result.update(sql=sql, status="LICENSED")
            except Exception as exc:
                result["error"] = f"{type(exc).__name__}: {exc}"
            result["telemetry"] = provider.telemetry.__dict__
        residency_stop.set()
        observer.join(timeout=3)
        result["partial_residency"] = any(
            0 < m.get("size_vram", 0) < m.get("size", 0) for m in resident
        )
        result["residency"] = resident[-4:]
        result["service_seconds"] = time.monotonic() - started
        result["attempts"] = budget.attempts[row["historical_attempts"] :]
    if row["payload"]:
        request = ProjectionInput.model_validate(row["payload"])
        a = review_projection(request).contract
        if (
            a.eligible
            and a.planned_sql
            and SQLSafetyPolicy(resolve_derived_columns=True)
            .evaluate(a.planned_sql, request.catalog)
            .allowed
        ):
            result.update(combined_sql=a.planned_sql, combined_origin="A")
        else:
            result.update(
                combined_sql=result["sql"] or request.sql,
                combined_origin="B" if result["sql"] else "C0",
            )
    else:
        result.update(combined_sql=None, combined_origin="C0")
    atomic_json(DIRECTORY / "case-result.json", result)


def run(full: bool, confirmed: bool):
    checked_plan()
    rows = read_json(DIRECTORY / "inputs.json")
    state_path = DIRECTORY / "state.json"
    old = read_json(state_path) if state_path.exists() else {}
    if old.get("phase") in {"FAILED", "RESOURCE_STOP"}:
        raise ValueError("Failed campaign requires investigation; no automatic resume")
    if old.get("phase") == "PAUSED" and not confirmed:
        raise ValueError("Deliberate resume requires --clock-confirmed-600")
    if old.get("boot") not in (None, boot_id()) and not confirmed:
        raise ValueError("Reboot requires --clock-confirmed-600 and recovery pilots")
    if full:
        gate_path = DIRECTORY / "quality-pass.json"
        if not gate_path.exists():
            raise ValueError("Full requires offline diagnostic quality pass")
        gate = read_json(gate_path)
        if (
            gate.get("source") != checked_plan()["source"]
            or not gate.get("passed")
            or gate.get("scored_N", 0) < 40
        ):
            raise ValueError("Quality gate does not match this frozen source")
    predictions = DIRECTORY / "predictions.jsonl"
    completed = prediction_prefix(predictions, [r["id"] for r in rows])
    target = len(rows) if full else 40
    pause = DIRECTORY / "pause-request.json"
    pause.unlink(missing_ok=True)

    def request_pause(*_):
        atomic_json(pause, {"pause": True})

    signal.signal(signal.SIGINT, request_pause)
    signal.signal(signal.SIGTERM, request_pause)
    child = ExperimentPlan(
        name=NAME,
        suite="spider",
        variant="semantic-b",
        root=str(ROOT),
        report=str(DIRECTORY / "spider.json"),
        predictions=str(predictions),
        wrapper_args=(),
        settings_environment=PROFILE.ollama_environment(),
        dotenv_sha256=dotenv_hash(),
    )
    sequence = SimpleNamespace(
        name=NAME,
        spider=child,
        profile=PROFILE.name,
        server_port=11435,
        backend_port=11436,
        models_dir="/mnt/c/Users/ADMIN/.ollama/models",
        benchmarks=(child,),
    )

    def save(phase, **extra):
        atomic_json(
            state_path,
            {
                "phase": phase,
                "completed": completed,
                "target": target,
                "boot": boot_id(),
                "pid": os.getpid(),
                **extra,
            },
        )

    with workload_lease(DIRECTORY / "campaign.lock"):
        save("PREFLIGHT")
        try:
            with WindowsHostMonitor() as host, GpuMonitor() as gpu:
                sample = observe_resources(host, gpu)
                atomic_json(DIRECTORY / "idle.json", sample.__dict__)
                reason = unsafe_reason(sample, PROFILE.limits)
                if reason:
                    atomic_json(
                        DIRECTORY / "idle.resource-stop.json",
                        {"reason": reason, "sample": sample.__dict__},
                    )
                    save("RESOURCE_STOP", reason=reason)
                    raise ValueError(reason)
        except Exception as exc:
            atomic_json(DIRECTORY / "preflight.resource-stop.json", {"reason": str(exc)})
            save("RESOURCE_STOP", reason=str(exc))
            raise
        with (DIRECTORY / "owned-server.log").open("a", buffering=1) as log:
            owner = OwnedServer(sequence, log)
            try:
                owner.start()
                owner.wait_ready()
                with httpx.Client(base_url="http://127.0.0.1:11435", timeout=10) as client:
                    response = client.get("/api/tags")
                    response.raise_for_status()
                    models = response.json()["models"]
                    digests = [m["digest"] for m in models if m.get("name") == "qwen3:14b-q4_K_M"]
                    if len(digests) != 1:
                        raise ValueError("Installed Qwen model identity unavailable")
                    model_path = DIRECTORY / "model-digest.json"
                    if model_path.exists() and read_json(model_path) != digests:
                        raise ValueError("Model digest changed since first pilot")
                    atomic_json(model_path, digests)
                # Guarded pilots: first pending case of EACH suite on every new boot/resume.
                pilots = set()
                for index in range(completed, target):
                    if pause.exists():
                        save("PAUSING")
                        break
                    owner.check()
                    save("RUNNING", case_id=rows[index]["id"], pilots=sorted(pilots))
                    began = time.monotonic()
                    env = {**os.environ, **PROFILE.ollama_environment()}
                    env["OLLAMA_BASE_URL"] = "http://127.0.0.1:11435"
                    # Keep native heartbeat and enforce hard case deadline while the guard runs.
                    stop = threading.Event()

                    worker_pid = []

                    def spawned(pid, worker_pid=worker_pid):
                        worker_pid.append(pid)

                    def heartbeat(stop=stop, worker_pid=worker_pid, began=began):
                        while not stop.wait(0.2):
                            owner.heartbeat()
                            if worker_pid and time.monotonic() - began > 900:
                                try:
                                    os.killpg(worker_pid[0], signal.SIGTERM)
                                except ProcessLookupError:
                                    pass
                                return

                    thread = threading.Thread(target=heartbeat, daemon=True)
                    thread.start()
                    try:
                        observation = guarded_process(
                            [
                                sys.executable,
                                "-m",
                                "scripts.run_guarded_semantic",
                                "worker",
                                "--index",
                                str(index),
                            ],
                            cwd=ROOT,
                            environment=env,
                            base_url=env["OLLAMA_BASE_URL"],
                            stop_path=DIRECTORY / "worker.resource-stop.json",
                            limits=PROFILE.limits,
                            cooldown_seconds=60,
                            on_spawn=spawned,
                        )
                    finally:
                        stop.set()
                        thread.join()
                    owner.check()
                    result = read_json(DIRECTORY / "case-result.json")
                    result.update(wall_seconds=time.monotonic() - began, resources=observation)
                    with predictions.open("a") as handle:
                        handle.write(json.dumps(result, ensure_ascii=False) + "\n")
                        handle.flush()
                        os.fsync(handle.fileno())
                    completed += 1
                    if rows[index]["payload"] and rows[index]["historical_attempts"] < 3:
                        if not result.get("partial_residency") or (
                            rows[index]["suite"] not in pilots and not result.get("requirements")
                        ):
                            raise ValueError(
                                "Pilot/model request failed or actual partial offload unverified"
                            )
                    pilots.add(rows[index]["suite"])
                    print(
                        json.dumps(
                            {"completed": completed, "target": target, "last": result},
                            ensure_ascii=False,
                        ),
                        flush=True,
                    )
                    if completed == 2:
                        save("PILOTS_COMPLETE")
                        break
            except BaseException as exc:
                save(
                    "RESOURCE_STOP" if list(DIRECTORY.glob("*.resource-stop.json")) else "FAILED",
                    reason=str(exc),
                )
                raise
            finally:
                owner.close()
        save(
            "PAUSED"
            if pause.exists() or completed < target
            else "DIAGNOSTIC_COMPLETE"
            if not full
            else "COMPLETE"
        )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "action", choices=["prepare", "run", "worker", "start", "resume", "pause", "status"]
    )
    p.add_argument("--index", type=int)
    p.add_argument("--full", action="store_true")
    p.add_argument("--clock-confirmed-600", action="store_true")
    a = p.parse_args()
    if a.action == "prepare":
        prepare()
        seal()
    elif a.action == "worker":
        worker(a.index)
    elif a.action == "pause":
        atomic_json(DIRECTORY / "pause-request.json", {"pause": True})
    elif a.action == "status":
        print((DIRECTORY / "state.json").read_text())
    elif a.action == "run":
        run(a.full, a.clock_confirmed_600)
    else:
        command = [sys.executable, "-m", "scripts.run_guarded_semantic", "run"]
        if a.full:
            command.append("--full")
        if a.clock_confirmed_600:
            command.append("--clock-confirmed-600")
        target = f"{SESSION}:0.0"
        exists = (
            subprocess.run(["tmux", "has-session", "-t", SESSION], capture_output=True).returncode
            == 0
        )
        shell = "exec " + shlex.join(command)
        if exists:
            dead = subprocess.check_output(
                ["tmux", "display-message", "-p", "-t", target, "#{pane_dead}"], text=True
            ).strip()
            if dead != "1":
                raise ValueError("Session is already active")
            subprocess.run(
                ["tmux", "respawn-pane", "-t", target, "-c", str(ROOT), shell], check=True
            )
        else:
            subprocess.run(
                ["tmux", "new-session", "-d", "-s", SESSION, "-c", str(ROOT)], check=True
            )
            subprocess.run(
                ["tmux", "set-option", "-w", "-t", target, "remain-on-exit", "on"], check=True
            )
            subprocess.run(["tmux", "send-keys", "-t", target, "-l", shell], check=True)
            subprocess.run(["tmux", "send-keys", "-t", target, "Enter"], check=True)
        print(f"tmux attach -t {SESSION}")


if __name__ == "__main__":
    main()
