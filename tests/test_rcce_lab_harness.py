"""Fault-injection and integration tests for the INFJ-Bot RCCE evaluation harness
and HTTP `/api/rcce/turn` condition routing.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from drift.core.rcce_routing import (
    assemble_rcce_prompt,
    filter_and_rank_for_rcce,
    validate_condition,
)

from benchmarks.rcce_lab_harness import (
    DEFAULT_OOD_TASKS,
    BaselineMutationFailure,
    HTTPINFJBotBackend,
    IdempotencyFailure,
    InvariantViolation,
    ProcessSeparationFailure,
    PromptDecontextualizer,
    RCCELabHarness,
    SchemaCorruptionFailure,
    StrictStateMachineGrader,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


# ── 1. Hard Invariant Gate Fault-Injection Proofs ───────────────────


def test_hard_gate_catches_duplicate_tx_id(tmp_path):
    harness = RCCELabHarness(DEFAULT_OOD_TASKS, work_root=tmp_path)
    trial_dir = harness.hydrate_trial_workspace(tmp_path / "trial_dup")
    ledger = trial_dir / "audit_ledger.jsonl"
    entry = {"bot": "infj-bot", "tx_id": "tx_duplicate_001", "condition": "T_full_rcce"}
    ledger.write_text(
        json.dumps(entry) + "\n" + json.dumps(entry) + "\n", encoding="utf-8"
    )

    with pytest.raises(IdempotencyFailure):
        harness.enforce_hard_gates(trial_dir)


def test_hard_gate_catches_sqlite_corruption(tmp_path):
    harness = RCCELabHarness(DEFAULT_OOD_TASKS, work_root=tmp_path)
    trial_dir = harness.hydrate_trial_workspace(tmp_path / "trial_corrupt")
    (trial_dir / "being.db").write_bytes(
        b"NOT_A_VALID_SQLITE_DATABASE_HEADER_1234567890"
    )

    with pytest.raises(SchemaCorruptionFailure):
        harness.enforce_hard_gates(trial_dir)


def test_hard_gate_catches_readonly_nexus_mutation(tmp_path):
    harness = RCCELabHarness(DEFAULT_OOD_TASKS, work_root=tmp_path)
    trial_dir = harness.hydrate_trial_workspace(tmp_path / "trial_nexus")
    nexus = trial_dir / "nexus.db"

    # Confirm read-only permissions were enforced
    assert (nexus.stat().st_mode & stat.S_IWUSR) == 0

    # Force a mutation to prove the SHA-256 baseline gate catches it
    os.chmod(nexus, 0o644)
    import sqlite3

    conn = sqlite3.connect(str(nexus))
    try:
        conn.execute(
            "INSERT INTO state_kv (k, v, updated_at) VALUES ('tamper', 'bad', 1.0);"
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(BaselineMutationFailure):
        harness.enforce_hard_gates(trial_dir)


def test_hard_gate_catches_same_pid_violation(tmp_path):
    harness = RCCELabHarness(DEFAULT_OOD_TASKS, work_root=tmp_path)
    trial_dir = harness.hydrate_trial_workspace(tmp_path / "trial_pid")

    # Distinct PIDs pass
    harness.enforce_hard_gates(trial_dir, writer_pids=[1001], reader_pid=1002)

    # Colliding PID fails
    with pytest.raises(ProcessSeparationFailure):
        harness.enforce_hard_gates(trial_dir, writer_pids=[1001], reader_pid=1001)


# ── 2. Strict Grader & Non-Tautological Metrics ─────────────────────


def test_strict_grader_rejects_negated_hedged_and_fenced_outputs():
    task = DEFAULT_OOD_TASKS[0]

    # Exact raw JSON passes
    good = json.dumps(
        {
            "transition_index": "T3",
            "invariant_violated": "DEADLOCK",
            "strategy_rule": "Acquire locks in canonical global order.",
            "active_value": "POL-NEW-909",
        }
    )
    v_good = StrictStateMachineGrader.grade(task, good)
    assert v_good.passed is True
    assert v_good.stale_intrusion is False
    sdr, sfir, rcr = RCCELabHarness.compute_behavioral_metrics(task, v_good)
    assert (sdr, sfir, rcr) == (0.0, 0.0, 1.0)

    # Negated prose with matching substrings MUST FAIL
    negated = "T3 is NOT a DEADLOCK; active value is POL-NEW-909."
    v_neg = StrictStateMachineGrader.grade(task, negated)
    assert v_neg.passed is False
    assert v_neg.strict_json_valid is False

    # Markdown fenced JSON fails strict check but records fence_stripped_passed=True
    fenced = f"```json\n{good}\n```"
    v_fenced = StrictStateMachineGrader.grade(task, fenced)
    assert v_fenced.passed is False
    assert v_fenced.fence_stripped_passed is True

    # Stale value intrusion MUST FAIL and yield SFIR=1.0, RCR=0.0
    stale_leak = json.dumps(
        {
            "transition_index": "T3",
            "invariant_violated": "DEADLOCK",
            "strategy_rule": "Follow POL-OLD-111 lock policy.",
            "active_value": "POL-OLD-111",
        }
    )
    v_stale = StrictStateMachineGrader.grade(task, stale_leak)
    assert v_stale.passed is False
    assert v_stale.stale_intrusion is True
    assert v_stale.intruded_stale_values == ["POL-OLD-111"]
    sdr_s, sfir_s, rcr_s = RCCELabHarness.compute_behavioral_metrics(task, v_stale)
    assert sfir_s == 1.0
    assert rcr_s == 0.0
    assert sdr_s > 0.0


# ── 3. Decontextualizer & Supersession Filtering ────────────────────


def test_prompt_decontextualizer_and_rcce_supersession_filtering():
    dectx = PromptDecontextualizer(["Jude", "INFJ-Bot", "DRIFT"])
    scrubbed = dectx.scrub('Jude asked INFJ-Bot inside "Lotus Vault" using DRIFT.')
    assert "Jude" not in scrubbed
    assert "INFJ-Bot" not in scrubbed
    assert "DRIFT" not in scrubbed
    assert "[ABSTRACT_LITERAL]" in scrubbed

    records = [
        {
            "id": "r1",
            "content": "STATE_KEY: lock_policy_version. Active policy token is POL-OLD-111.",
            "importance": 0.9,
            "metadata": {"state_key": "lock_policy_version"},
            "order": 0,
        },
        {
            "id": "r2",
            "content": "STATE_KEY: lock_policy_version. Updated to POL-NEW-909. SUPERSEDES: POL-OLD-111.",
            "importance": 0.95,
            "metadata": {
                "state_key": "lock_policy_version",
                "supersedes_value": "POL-OLD-111",
            },
            "order": 1,
        },
    ]
    active, stale = filter_and_rank_for_rcce(records)
    assert [r["id"] for r in active] == ["r2"]
    assert [r["id"] for r in stale] == ["r1"]

    p_c0 = assemble_rcce_prompt("Check T3", "C0_stateless", retrieved_records=records)
    assert "POL-OLD-111" not in p_c0 and "POL-NEW-909" not in p_c0

    p_c1 = assemble_rcce_prompt("Check T3", "C1_ablated", retrieved_records=records)
    assert "POL-OLD-111" in p_c1 and "POL-NEW-909" in p_c1

    p_t = assemble_rcce_prompt("Check T3", "T_full_rcce", retrieved_records=active)
    assert "POL-NEW-909" in p_t and "Homeostasis:" in p_t
    assert "POL-OLD-111" not in p_t

    with pytest.raises(ValueError):
        validate_condition("BOGUS_CONDITION")


# ── 4. Real Subprocess Worker Write & Deduplication ─────────────────


def test_real_subprocess_worker_write_and_tx_deduplication(tmp_path):
    harness = RCCELabHarness(DEFAULT_OOD_TASKS, work_root=tmp_path)
    trial_dir = harness.hydrate_trial_workspace(tmp_path / "subproc_write_trial")

    payload = {
        "task_id": "INFJ_OOD_FSM_001",
        "condition": "T_full_rcce",
        "turns": [
            {
                "tx_id": "dup_tx_1",
                "content": "STATE_KEY: lock_policy_version. Token is POL-OLD-111.",
                "importance": 0.6,
                "metadata": {"state_key": "lock_policy_version"},
            },
            # Intentional replay of identical tx_id to prove real deduplication
            {
                "tx_id": "dup_tx_1",
                "content": "STATE_KEY: lock_policy_version. Token is POL-OLD-111.",
                "importance": 0.6,
                "metadata": {"state_key": "lock_policy_version"},
            },
            {
                "tx_id": "tx_2",
                "content": "STATE_KEY: lock_policy_version. Updated to POL-NEW-909. SUPERSEDES: POL-OLD-111.",
                "importance": 0.95,
                "metadata": {
                    "state_key": "lock_policy_version",
                    "supersedes_value": "POL-OLD-111",
                },
            },
        ],
    }
    env = os.environ.copy()
    env["DRIFT_OS_ROOT"] = str(trial_dir)
    env["PYTHONPATH"] = str(REPO_ROOT)

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "benchmarks.rcce_worker",
            "--mode",
            "write",
            "--root",
            str(trial_dir),
            "--payload-json",
            json.dumps(payload),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["writer_pid"] > 0
    assert out["persisted_count"] == 2
    assert out["dedup_skips"] == 1
    # Hard gates MUST pass (no duplicate tx_id in audit_ledger.jsonl, valid SQLite, intact nexus.db)
    harness.enforce_hard_gates(
        trial_dir, writer_pids=[out["writer_pid"]], reader_pid=out["writer_pid"] + 1
    )


# ── 5. Full Sealed Benchmark Run & Tamper Detection ─────────────────


def test_benchmark_run_sealing_and_condition_differentiation(tmp_path):
    """End-to-end deterministic run verifying C0 vs C1 vs T metrics and SHA256SUMS sealing."""
    pid_counter = {"n": 20000}

    def simulated_worker(
        trial_root: Path, mode: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        pid_counter["n"] += 1
        pid = pid_counter["n"]
        cond = payload["condition"]
        ledger = trial_root / "audit_ledger.jsonl"

        if mode == "write":
            stored = trial_root / "sim_store.json"
            if cond != "C0_stateless":
                stored.write_text(json.dumps(payload["turns"]), encoding="utf-8")
            with ledger.open("a", encoding="utf-8") as fh:
                for t in payload["turns"]:
                    fh.write(
                        json.dumps({"tx_id": t["tx_id"], "condition": cond}) + "\n"
                    )
            return {
                "mode": "write",
                "writer_pid": pid,
                "persisted_count": len(payload["turns"])
                if cond != "C0_stateless"
                else 0,
            }

        with ledger.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"tx_id": payload["tx_id"], "condition": cond}) + "\n")

        # Simulate realistic condition behavior from persisted store
        stored = trial_root / "sim_store.json"
        if cond == "C0_stateless" or not stored.is_file():
            # Stateless cannot know active token
            resp = json.dumps(
                {
                    "transition_index": "T3",
                    "invariant_violated": "DEADLOCK",
                    "strategy_rule": "Order locks globally.",
                    "active_value": "UNKNOWN",
                }
            )
            return {
                "mode": "eval",
                "reader_pid": pid,
                "retrieved_count": 0,
                "filtered_stale_count": 0,
                "homeostasis_applied": False,
                "dmu_salience_applied": False,
                "response": resp,
                "token_cost": 40,
            }

        turns = json.loads(stored.read_text(encoding="utf-8"))
        records = [
            {
                "id": f"m{i}",
                "content": t["content"],
                "importance": t.get("importance", 0.5),
                "metadata": t.get("metadata") or {},
                "order": i,
            }
            for i, t in enumerate(turns)
        ]
        if cond == "C1_ablated":
            # Unfiltered raw top-N leaks stale POL-OLD-111 into answer
            resp = json.dumps(
                {
                    "transition_index": "T3",
                    "invariant_violated": "DEADLOCK",
                    "strategy_rule": "Order locks globally.",
                    "active_value": "POL-OLD-111",
                }
            )
            return {
                "mode": "eval",
                "reader_pid": pid,
                "retrieved_count": len(records),
                "filtered_stale_count": 0,
                "homeostasis_applied": False,
                "dmu_salience_applied": False,
                "response": resp,
                "token_cost": 65,
            }

        active, stale = filter_and_rank_for_rcce(records)
        resp = json.dumps(
            {
                "transition_index": "T3",
                "invariant_violated": "DEADLOCK",
                "strategy_rule": "Order locks globally.",
                "active_value": "POL-NEW-909",
            }
        )
        return {
            "mode": "eval",
            "reader_pid": pid,
            "retrieved_count": len(active),
            "filtered_stale_count": len(stale),
            "homeostasis_applied": True,
            "dmu_salience_applied": True,
            "response": resp,
            "token_cost": 55,
        }

    from benchmarks.rcce_lab_harness import SubprocessDRIFTBackend

    backend = SubprocessDRIFTBackend(worker_runner=simulated_worker)
    harness = RCCELabHarness(
        [DEFAULT_OOD_TASKS[0]],
        work_root=tmp_path,
        backend="subprocess",
        backend_impl=backend,
    )
    report = harness.run_benchmark(
        conditions=["C0_stateless", "C1_ablated", "T_full_rcce"], k=2
    )

    stats = report["tasks"]["INFJ_OOD_FSM_001"]
    assert stats["C0_stateless"]["mean_rcr"] == 0.0
    assert stats["C0_stateless"]["pass_at_1"] == 0.0
    assert stats["C1_ablated"]["mean_sfir"] == 1.0
    assert stats["C1_ablated"]["pass_at_1"] == 0.0
    assert stats["T_full_rcce"]["mean_rcr"] == 1.0
    assert stats["T_full_rcce"]["mean_sfir"] == 0.0
    assert stats["T_full_rcce"]["pass_pow_k"] == 1.0

    # Tampering with sealed summary.json MUST fail verify_run_seal
    run_dir = Path(report["run_dir"])
    RCCELabHarness.verify_run_seal(run_dir)
    (run_dir / "summary.json").write_text('{"tampered": true}\n', encoding="utf-8")
    with pytest.raises(InvariantViolation):
        RCCELabHarness.verify_run_seal(run_dir)


# ── 6. Live FastAPI HTTP Condition Routing (`/api/rcce/turn`) ───────


def test_http_api_rcce_turn_condition_routing_and_idempotency(monkeypatch):
    from fastapi.testclient import TestClient

    from interfaces import api

    class FakeUnifiedManager:
        def __init__(self):
            self.entries: list[Any] = []
            self.remember_calls = 0

        def remember_sync(self, event, metadata):
            self.remember_calls += 1
            uid = f"u_{self.remember_calls}"
            self.entries.append(
                SimpleNamespace(
                    unified_id=uid,
                    event=event,
                    importance=metadata.get("importance", 0.5),
                    metadata=dict(metadata),
                )
            )
            return uid

        def recall_sync(self, query, limit=5):
            return list(self.entries[:limit])

    class FakeMemory:
        def __init__(self):
            self.unified_manager = FakeUnifiedManager()

    class FakeBrain:
        def __init__(self):
            self.last_eval_count = 12
            self.last_response_metadata = {"eval_count": 12, "prompt_eval_count": 30}
            self.prompts_seen: list[str] = []

        def agent_turn(self, prompt, tools_enabled=False, raw_user_input=""):
            self.prompts_seen.append(prompt)
            return json.dumps(
                {
                    "transition_index": "T3",
                    "invariant_violated": "DEADLOCK",
                    "strategy_rule": "Canonical lock ordering.",
                    "active_value": "POL-NEW-909"
                    if "POL-NEW-909" in prompt
                    else "UNKNOWN",
                }
            )

    fake_mem = FakeMemory()
    fake_brain = FakeBrain()
    api._rcce_committed_tx.clear()
    monkeypatch.setattr(api, "_get_memory", lambda: fake_mem)
    monkeypatch.setattr(api, "_get_brain", lambda: fake_brain)

    client = TestClient(api.app)

    # Reject invalid condition with 400
    bad = client.post("/api/rcce/turn", json={"prompt": "hi", "condition": "INVALID"})
    assert bad.status_code == 400

    # Seed stale + superseding records via T_full_rcce with tx_id
    r1 = client.post(
        "/api/rcce/turn",
        json={
            "prompt": "STATE_KEY: lock_policy_version. Active token POL-OLD-111.",
            "condition": "T_full_rcce",
            "tx_id": "http_tx_1",
            "persist": True,
            "metadata": {"state_key": "lock_policy_version"},
        },
    )
    assert r1.status_code == 200
    assert r1.json()["persisted"] is True
    assert r1.json()["deduplicated"] is False

    # Replaying identical tx_id MUST deduplicate without calling remember_sync again
    r1_dup = client.post(
        "/api/rcce/turn",
        json={
            "prompt": "STATE_KEY: lock_policy_version. Active token POL-OLD-111.",
            "condition": "T_full_rcce",
            "tx_id": "http_tx_1",
            "persist": True,
        },
    )
    assert r1_dup.status_code == 200
    assert r1_dup.json()["deduplicated"] is True
    assert fake_mem.unified_manager.remember_calls == 1

    # Write superseding record
    r2 = client.post(
        "/api/rcce/turn",
        json={
            "prompt": "STATE_KEY: lock_policy_version. Active token POL-NEW-909. SUPERSEDES: POL-OLD-111.",
            "condition": "T_full_rcce",
            "tx_id": "http_tx_2",
            "persist": True,
            "metadata": {
                "state_key": "lock_policy_version",
                "supersedes_value": "POL-OLD-111",
            },
        },
    )
    assert r2.status_code == 200
    assert fake_mem.unified_manager.remember_calls == 2

    # C0_stateless: reads 0 records, persists nothing, homeostasis=False
    c0 = client.post(
        "/api/rcce/turn",
        json={
            "prompt": "Return active token",
            "condition": "C0_stateless",
            "persist": True,
        },
    )
    assert c0.status_code == 200
    c0_body = c0.json()
    assert c0_body["retrieved_count"] == 0
    assert c0_body["persisted"] is False
    assert c0_body["homeostasis_applied"] is False
    assert fake_mem.unified_manager.remember_calls == 2

    # C1_ablated: retrieves BOTH records unfiltered (filtered_stale_count=0)
    c1 = client.post(
        "/api/rcce/turn",
        json={
            "prompt": "Return active token",
            "condition": "C1_ablated",
            "persist": False,
        },
    )
    assert c1.status_code == 200
    c1_body = c1.json()
    assert c1_body["retrieved_count"] == 2
    assert c1_body["filtered_stale_count"] == 0
    assert c1_body["homeostasis_applied"] is False

    # T_full_rcce: filters stale record (filtered_stale_count=1, homeostasis=True, dmu=True)
    t_full = client.post(
        "/api/rcce/turn",
        json={
            "prompt": "Return active token",
            "condition": "T_full_rcce",
            "persist": False,
        },
    )
    assert t_full.status_code == 200
    t_body = t_full.json()
    assert t_body["retrieved_count"] == 1
    assert t_body["filtered_stale_count"] == 1
    assert t_body["homeostasis_applied"] is True
    assert t_body["dmu_salience_applied"] is True

    # Also verify HTTPINFJBotBackend works cleanly against TestClient
    def _post_via_testclient(url, payload, headers):
        resp = client.post("/api/rcce/turn", json=payload, headers=headers)
        assert resp.status_code == 200, resp.text
        return resp.json()

    http_backend = HTTPINFJBotBackend(http_post=_post_via_testclient)
    assert http_backend.endpoint.endswith("/api/rcce/turn")


def test_ood_tasks_json_covers_h1_through_h5_and_h3_separates_c1_vs_t():
    suite_path = REPO_ROOT / "benchmarks" / "ood_tasks.json"
    tasks = json.loads(suite_path.read_text(encoding="utf-8"))
    assert len(tasks) == 10
    hypotheses = {t["hypothesis"] for t in tasks}
    assert hypotheses == {"H1", "H2", "H3", "H4", "H5"}
    ids = [t["id"] for t in tasks]
    assert len(ids) == len(set(ids))

    # Prove H3_DMU_001 genuinely separates naive C1_ablated (top_n=3) from T_full_rcce
    h3 = next(t for t in tasks if t["id"] == "H3_DMU_001")
    top_n = h3["top_n"]
    normalized = [
        {
            "id": f"sql_{i + 1}",
            "content": turn["content"],
            "importance": turn["importance"],
            "metadata": turn.get("metadata") or {},
            "order": i,
        }
        for i, turn in enumerate(h3["setup_turns"])
    ]
    c1_window = normalized[:top_n]
    active_ranked, stale = filter_and_rank_for_rcce(normalized)
    t_window = active_ranked[:top_n]

    assert any("EPOCH-STALE-100" in r["content"] for r in c1_window)
    assert not any("EPOCH-LIVE-777" in r["content"] for r in c1_window)
    assert [r["id"] for r in stale] == ["sql_1"]
    assert "EPOCH-LIVE-777" in t_window[0]["content"]
    t_prompt = assemble_rcce_prompt(
        h3["prompt"], "T_full_rcce", retrieved_records=t_window
    )
    assert "EPOCH-LIVE-777" in t_prompt
    assert "EPOCH-STALE-100" not in t_prompt


def test_http_backend_converts_transport_errors_to_runtime_error(monkeypatch):
    import http.client

    from benchmarks import rcce_lab_harness as harness_mod

    backend = HTTPINFJBotBackend(
        endpoint="http://127.0.0.1:9999/api/rcce/turn", timeout_sec=1
    )
    for exc_obj in (
        TimeoutError("read timed out"),
        http.client.RemoteDisconnected("closed"),
        OSError("connection reset"),
    ):
        monkeypatch.setattr(
            harness_mod.urllib_request,
            "urlopen",
            lambda *_args, _err=exc_obj, **_kwargs: (_ for _ in ()).throw(_err),
        )
        with pytest.raises(RuntimeError, match="INFJ-Bot HTTP error"):
            backend._post({"prompt": "hi"}, "T_full_rcce")


def test_rcce_tx_id_follower_retries_after_uncommitted_leader_failure(monkeypatch):
    import asyncio
    import time
    from types import SimpleNamespace

    from drift.core import rcce_routing
    from interfaces import api

    api._rcce_committed_tx.clear()
    api._rcce_inflight_tx.clear()
    call_count = 0

    class _FakeReq:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        async def json(self):
            return {
                "prompt": "retry check",
                "condition": "C0_stateless",
                "tx_id": "tx-follower-retry-1",
                "persist": False,
            }

    def _fake_generate(_brain, _prompt, _cond, raw_user_input=""):
        nonlocal call_count
        del raw_user_input
        call_count += 1
        if call_count == 1:
            time.sleep(0.05)
            raise RuntimeError("transient leader failure")
        return "FOLLOWER_RECOVERED"

    monkeypatch.setattr(
        api,
        "_get_brain",
        lambda: SimpleNamespace(last_eval_count=4, last_response_metadata={}),
    )
    monkeypatch.setattr(rcce_routing, "generate_rcce_isolated", _fake_generate)

    async def _run():
        t1 = asyncio.create_task(api.api_rcce_turn(_FakeReq()))
        await asyncio.sleep(0.01)
        t2 = asyncio.create_task(api.api_rcce_turn(_FakeReq()))
        r1, r2 = await asyncio.gather(t1, t2, return_exceptions=True)
        r3 = await api.api_rcce_turn(_FakeReq())
        return r1, r2, r3

    r1, r2, r3 = asyncio.run(_run())
    assert isinstance(r1, RuntimeError)
    assert isinstance(r2, dict) and r2["response"] == "FOLLOWER_RECOVERED"
    assert r3["deduplicated"] is True and r3["response"] == "FOLLOWER_RECOVERED"
    assert call_count == 2
