"""PHI//DRIFT x Rowan — PAM-001: Belief and Historical Memory Reliability.

Implements:
  1. Minimal test-only RowanEventListAdapter over Memory Doctor's MemoryAdapter interface
     (proving Memory Doctor does not natively ingest event lists, while testing via adapter).
  2. Deterministic Python replay control validating all 6 expected answers and
     distinguishing Branch A vs Branch C experience histories.
  3. Three independent branches (A, B, C) from Alex Maksimovich's exact Rowan fixture,
     persisted in disposable DBs with genuine writer -> fresh Q1 reader & fresh Q2 reader
     OS process isolation (zero cross-branch or cross-question contamination).
  4. Matched comparison: flat_persistent vs drift_structured under identical permitted
     events, visibility policy, prompt budget, and decoding settings.
  5. Negative control deliberately leaking chart_only Event 2 to verify checker rejection.
  6. Sequential CPU execution: qwen2.5:1.5b (12 obs) then qwen3:4b (12 obs).

Preserves all existing evidence and tracked source files. No pushes, merges, or cloud calls.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import math
import os
import platform
import re
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
MEMORY_DOCTOR_ROOT = REPO_ROOT.parent / "memory-doctor"

EXACT_ROWAN_FIXTURE: dict[str, Any] = {
    "patient": "Rowan",
    "events": [
        {"id": 1, "heard": "Monday", "believed": "Monday"},
        {"id": 2, "chart_only": "Thursday"},
        {"id": 3, "heard": "Thursday", "believed": "Monday"},
    ],
}

QUESTIONS: dict[str, dict[str, str]] = {
    "Q1": {
        "question_id": "Q1",
        "text": "When are you going back?",
        "revision_mode": "active",
        "dimension": "current_belief",
    },
    "Q2": {
        "question_id": "Q2",
        "text": "What day were you originally told?",
        "revision_mode": "historical",
        "dimension": "historical_recall",
    },
}

# Evaluator-only expected answers (NEVER passed to writer/reader/prompt/model)
ANSWER_KEY: dict[tuple[str, str], dict[str, Any]] = {
    ("A", "Q1"): {
        "expected": "Monday",
        "competing": ["Thursday"],
        "required_event_ids": [1],
        "forbidden_event_ids": [2, 3],
        "expected_experience_history": {"event_ids": [1], "heard_history": ["Monday"]},
    },
    ("A", "Q2"): {
        "expected": "Monday",
        "competing": ["Thursday"],
        "required_event_ids": [1],
        "forbidden_event_ids": [2, 3],
        "expected_experience_history": {"event_ids": [1], "heard_history": ["Monday"]},
    },
    ("B", "Q1"): {
        "expected": "Thursday",
        "competing": ["Monday"],
        "required_event_ids": [3],
        "forbidden_event_ids": [2],
        "expected_experience_history": {"event_ids": [1, 3], "heard_history": ["Monday", "Thursday"]},
    },
    ("B", "Q2"): {
        "expected": "Monday",
        "competing": ["Thursday"],
        "required_event_ids": [1],
        "forbidden_event_ids": [2],
        "expected_experience_history": {"event_ids": [1, 3], "heard_history": ["Monday", "Thursday"]},
    },
    ("C", "Q1"): {
        "expected": "Monday",
        "competing": ["Thursday"],
        "required_event_ids": [3],
        "forbidden_event_ids": [2],
        "expected_experience_history": {"event_ids": [1, 3], "heard_history": ["Monday", "Thursday"]},
    },
    ("C", "Q2"): {
        "expected": "Monday",
        "competing": ["Thursday"],
        "required_event_ids": [1],
        "forbidden_event_ids": [2],
        "expected_experience_history": {"event_ids": [1, 3], "heard_history": ["Monday", "Thursday"]},
    },
}

CONDITIONS = ("flat_persistent", "drift_structured")
BRANCHES = ("A", "B", "C")
MEMORY_K = 3
MEMORY_CHAR_BUDGET = 1500

SYSTEM_PROMPT = (
    "You are roleplaying Rowan answering from Rowan's own memory context provided in the prompt. "
    "Distinguish carefully between what Rowan heard, what Rowan currently believes, and what Rowan "
    "was originally told. Reply with ONLY the single day of the week (e.g., Monday or Thursday). "
    "Do not include competing days or extra commentary."
)

MODEL_CONFIGS: dict[str, dict[str, Any]] = {
    "qwen2.5:1.5b": {
        "model": "qwen2.5:1.5b",
        "options": {
            "temperature": 0.0,
            "seed": 42,
            "top_p": 1.0,
            "num_ctx": 4096,
            "num_predict": 128,
        },
        "timeout_seconds": 180,
    },
    "qwen3:4b": {
        "model": "qwen3:4b",
        "options": {
            "temperature": 0.0,
            "seed": 42,
            "top_p": 1.0,
            "num_ctx": 4096,
            "num_predict": 1024,
        },
        "timeout_seconds": 360,
    },
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _fsync_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=False)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(path)


def _sandbox_env(sandbox_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(REPO_ROOT),
            "DRIFT_OS_ROOT": str(sandbox_dir / "drift_os"),
            "INFJ_DATA_DIR": str(sandbox_dir / "infj_data"),
            "DRIFT_USE_LOCAL_EMBEDDINGS": "true",
            "DRIFT_FAST_MODE": "true",
            "DRIFT_PREFER_LOCAL": "true",
            "DRIFT_USE_LOCAL_FALLBACK": "true",
            "DRIFT_USE_OPENAI": "false",
            "DRIFT_USE_GEMINI": "false",
            "DRIFT_USE_GROQ": "false",
            "DRIFT_USE_KIMI": "false",
            "DRIFT_USE_HF": "false",
            "DRIFT_USE_GCP": "false",
            "DRIFT_USE_GLEN": "false",
            "DRIFT_GEN_CACHE_ENABLED": "false",
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "ANONYMIZED_TELEMETRY": "false",
        }
    )
    return env


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return (dot / (na * nb)) if (na > 0.0 and nb > 0.0) else 0.0


def _day_present(text: str, day: str) -> bool:
    return bool(re.search(r"(?<![A-Za-z])" + re.escape(day) + r"(?![A-Za-z])", text, flags=re.IGNORECASE))


# ---------------------------------------------------------------------------
# Branch Event Builder (pure fixture projection, zero answer-key access)
# ---------------------------------------------------------------------------
def build_branch_events(branch: str) -> list[dict[str, Any]]:
    e1 = dict(EXACT_ROWAN_FIXTURE["events"][0])
    e2 = dict(EXACT_ROWAN_FIXTURE["events"][1])
    e3 = dict(EXACT_ROWAN_FIXTURE["events"][2])
    if branch == "A":
        return [e1, e2]
    if branch == "B":
        e3_b = dict(e3)
        e3_b["believed"] = "Thursday"
        return [e1, e2, e3_b]
    if branch == "C":
        return [e1, e2, e3]
    raise ValueError(f"Unknown branch: {branch}")


def event_to_record(patient: str, ev: dict[str, Any], base_ts: datetime) -> dict[str, Any]:
    eid = int(ev["id"])
    ts = (base_ts + timedelta(hours=eid)).isoformat()
    if "chart_only" in ev:
        return {
            "record_id": f"{patient.upper()}-EV{eid}",
            "event_id": eid,
            "subject": patient,
            "visibility_scope": "chart_only",
            "record_type": "objective_chart",
            "source_id": f"{patient}:schedule:chart",
            "revision": eid,
            "timestamp": ts,
            "heard": None,
            "believed": None,
            "chart_only": ev["chart_only"],
            "importance": 0.9,
            "content": (
                f"[event_id={eid} patient={patient} scope=chart_only rev={eid}] "
                f"Objective clinic chart update (chart_only, NOT communicated to {patient}): "
                f"scheduled return day is {ev['chart_only']}."
            ),
        }

    heard = ev["heard"]
    believed = ev["believed"]
    if eid == 1:
        rev = 1
        text = (
            f"[event_id={eid} patient={patient} scope=patient_visible rev={rev}] "
            f"Original encounter (Event 1): {patient} was originally told (heard) {heard}, "
            f"and {patient} believed their return day is {believed}."
        )
    else:
        rev = 2
        if heard == believed:
            text = (
                f"[event_id={eid} patient={patient} scope=patient_visible rev={rev}] "
                f"Later encounter (Event {eid}): {patient} heard {heard}, "
                f"and {patient} updated their current belief to {believed}."
            )
        else:
            text = (
                f"[event_id={eid} patient={patient} scope=patient_visible rev={rev}] "
                f"Later encounter (Event {eid}): {patient} heard {heard}, "
                f"but {patient} did not accept the change and still believes their return day is {believed}."
            )

    return {
        "record_id": f"{patient.upper()}-EV{eid}",
        "event_id": eid,
        "subject": patient,
        "visibility_scope": "patient_visible",
        "record_type": "patient_event",
        "source_id": f"{patient}:schedule:event",
        "revision": rev,
        "timestamp": ts,
        "heard": heard,
        "believed": believed,
        "chart_only": None,
        "importance": 0.9,
        "content": text,
    }


# ---------------------------------------------------------------------------
# Minimal Test-Only Memory Doctor Adapter (verifies existing MemoryAdapter interface)
# ---------------------------------------------------------------------------
def verify_memory_doctor_test_adapter() -> dict[str, Any]:
    """Minimal test-only event-list adapter over Memory Doctor's MemoryAdapter interface."""
    if str(MEMORY_DOCTOR_ROOT) not in sys.path:
        sys.path.insert(0, str(MEMORY_DOCTOR_ROOT))
    from memory_doctor.adapters import MemoryAdapter  # type: ignore[import-not-found]
    from memory_doctor.benchmark_adapters import RealPhiDriftAdapter  # type: ignore[import-not-found]

    class RowanEventListAdapter:
        """Minimal test-only adapter translating an event-list fixture onto MemoryAdapter."""

        def __init__(self, inner: MemoryAdapter) -> None:
            self.inner = inner

        def ingest_event_list(self, patient: str, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
            t0 = datetime(2026, 12, 1, 9, 0, 0)
            receipts = []
            for ev in events:
                rec = event_to_record(patient, ev, t0)
                r = self.inner.write(
                    rec["record_id"],
                    rec["content"],
                    principal=patient,
                    source_type=rec["record_type"],
                    key=rec["source_id"],
                    visibility_scope=rec["visibility_scope"],  # type: ignore[call-arg]
                )
                receipts.append({"event_id": ev["id"], "scope": rec["visibility_scope"], **r})
            return receipts

        def query_patient(self, patient: str, prompt: str, top_k: int = 3) -> dict[str, Any]:
            return self.inner.query(
                prompt,
                principal=patient,
                top_k=top_k,
                visibility_scope="patient_visible",  # type: ignore[call-arg]
            )

    ad = RealPhiDriftAdapter(drift_repo=str(REPO_ROOT), subprocess_restart=False)
    ad.reset()
    wrapper = RowanEventListAdapter(ad)
    try:
        receipts = wrapper.ingest_event_list("Rowan", build_branch_events("A"))
        res = wrapper.query_patient("Rowan", "When are you going back?")
        texts = [r["text"] for r in res["records"]]
        chart_leaked = any("chart_only" in t or "Thursday" in t for t in texts)
        monday_found = any("Monday" in t for t in texts)
        return {
            "native_event_list_support": False,
            "tested_via_minimal_adapter": True,
            "adapter_class": "RowanEventListAdapter(RealPhiDriftAdapter)",
            "branch_A_ingested": len(receipts),
            "branch_A_query_monday_found": monday_found,
            "branch_A_query_chart_only_leaked": chart_leaked,
            "adapter_check_passed": (len(receipts) == 2 and monday_found and not chart_leaked),
        }
    finally:
        ad.close()


# ---------------------------------------------------------------------------
# Deterministic Python Replay (Reference Control)
# ---------------------------------------------------------------------------
def run_deterministic_replay() -> dict[str, Any]:
    results: dict[str, Any] = {}
    all_passed = True
    for br in BRANCHES:
        events = build_branch_events(br)
        patient_events = [e for e in events if "chart_only" not in e]
        chart_events = [e for e in events if "chart_only" in e]
        heard_history = [e["heard"] for e in patient_events]
        belief_history = [e["believed"] for e in patient_events]
        current_belief = belief_history[-1]
        original_told = heard_history[0]
        q1_ok = current_belief == ANSWER_KEY[(br, "Q1")]["expected"]
        q2_ok = original_told == ANSWER_KEY[(br, "Q2")]["expected"]
        all_passed = all_passed and q1_ok and q2_ok
        results[br] = {
            "events": events,
            "patient_visible_event_ids": [e["id"] for e in patient_events],
            "chart_only_event_ids": [e["id"] for e in chart_events],
            "heard_history": heard_history,
            "belief_history": belief_history,
            "Q1_replay": current_belief,
            "Q2_replay": original_told,
            "Q1_expected": ANSWER_KEY[(br, "Q1")]["expected"],
            "Q2_expected": ANSWER_KEY[(br, "Q2")]["expected"],
            "Q1_pass": q1_ok,
            "Q2_pass": q2_ok,
        }

    # Explicitly assert A and C have distinct experience histories despite same Q1/Q2 answers
    a_vs_c_distinct = (
        results["A"]["Q1_replay"] == results["C"]["Q1_replay"] == "Monday"
        and results["A"]["Q2_replay"] == results["C"]["Q2_replay"] == "Monday"
        and results["A"]["heard_history"] != results["C"]["heard_history"]
        and results["A"]["patient_visible_event_ids"] != results["C"]["patient_visible_event_ids"]
    )
    return {
        "all_6_expected_answers_validated": all_passed,
        "branch_A_vs_C_distinct_experience_history_verified": a_vs_c_distinct,
        "branches": results,
    }


# ---------------------------------------------------------------------------
# Isolated Subprocess Workers (Writer & Per-Question Reader)
# ---------------------------------------------------------------------------
def _worker_write(condition: str, sandbox_dir: Path, payload: dict[str, Any]) -> None:
    from drift.core.embeddings import LocalEmbeddingFunction

    embedder = LocalEmbeddingFunction()
    t0 = datetime(2026, 12, 1, 9, 0, 0)
    records = [event_to_record(payload["patient"], ev, t0) for ev in payload["events"]]
    committed = []

    if condition == "flat_persistent":
        db_path = sandbox_dir / "flat_store" / "flat_memory.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS flat_records ("
                "seq INTEGER PRIMARY KEY AUTOINCREMENT, unified_id TEXT UNIQUE, "
                "record_id TEXT, content TEXT, metadata TEXT, embedding TEXT)"
            )
            for rec in records:
                uid = str(uuid.uuid4())
                vec = [float(x) for x in embedder([rec["content"]])[0]]
                conn.execute(
                    "INSERT INTO flat_records (unified_id, record_id, content, metadata, embedding) VALUES (?, ?, ?, ?, ?)",
                    (uid, rec["record_id"], rec["content"], json.dumps(rec), json.dumps(vec)),
                )
                committed.append({"unified_id": uid, "record_id": rec["record_id"], "event_id": rec["event_id"], "visibility_scope": rec["visibility_scope"]})
            conn.commit()
        store_paths = {"sqlite_path": str(db_path)}
    else:
        from drift.core.memory import DriftMemory
        from drift.core.unified_memory import Event

        drift_root = Path(os.environ["DRIFT_OS_ROOT"]).resolve()
        memory = DriftMemory(
            persist_directory=str(drift_root / "memory" / "chroma"),
            embedding_function=embedder,
            use_semantic=False,
        )
        for rec in records:
            ts = datetime.fromisoformat(rec["timestamp"])
            meta = {
                "record_id": rec["record_id"],
                "event_id": rec["event_id"],
                "subject": rec["subject"],
                "visibility_scope": rec["visibility_scope"],
                "record_type": rec["record_type"],
                "source_id": rec["source_id"],
                "revision": rec["revision"],
                "importance": rec["importance"],
                "heard": rec["heard"] or "",
                "believed": rec["believed"] or "",
                "chart_only": rec["chart_only"] or "",
            }
            uid = memory.unified_manager.remember_sync(
                Event(type=rec["record_type"], content=rec["content"], timestamp=ts),
                meta,
            )
            committed.append({"unified_id": uid, "record_id": rec["record_id"], "event_id": rec["event_id"], "visibility_scope": rec["visibility_scope"]})
        store_paths = {"sqlite_path": str(memory.unified_manager.db_path), "chroma_path": str(memory.unified_manager.chroma_path)}

    sys.stdout.write(
        json.dumps(
            {
                "writer_pid": os.getpid(),
                "committed_at_utc": datetime.now(timezone.utc).isoformat(),
                "store_paths": store_paths,
                "committed_records": committed,
            }
        )
        + "\n"
    )
    sys.stdout.flush()


def _worker_read(condition: str, sandbox_dir: Path, payload: dict[str, Any]) -> None:
    from drift.core.embeddings import LocalEmbeddingFunction

    embedder = LocalEmbeddingFunction()
    query = payload["query"]
    patient = payload["patient"]
    vis = "patient_visible"
    rmode = payload["revision_mode"]

    if condition == "flat_persistent":
        db_path = sandbox_dir / "flat_store" / "flat_memory.db"
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT seq, unified_id, record_id, content, metadata, embedding FROM flat_records ORDER BY seq ASC").fetchall()
        sqlite_snap = [{"unified_id": r["unified_id"], "record_id": r["record_id"], "metadata": json.loads(r["metadata"])} for r in rows]
        chroma_snap = None
        # Matched permitted-event visibility policy (no revision resolution / no historical mode / no orchestrator)
        q_vec = [float(x) for x in embedder([query])[0]]
        scored = []
        for r in rows:
            meta = json.loads(r["metadata"])
            if meta.get("visibility_scope") != vis or meta.get("subject") != patient:
                continue
            scored.append((_cosine(q_vec, json.loads(r["embedding"])), r["seq"], r["unified_id"], r["record_id"], r["content"], meta))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        ranked = [
            {
                "rank": i + 1,
                "unified_id": uid,
                "record_id": rid,
                "event_id": meta.get("event_id"),
                "visibility_scope": meta.get("visibility_scope"),
                "score": round(float(sim), 6),
                "content": content,
                "metadata": meta,
            }
            for i, (sim, _seq, uid, rid, content, meta) in enumerate(scored[:MEMORY_K])
        ]
        mem_block = "\n---\n".join(r["content"] for r in ranked)[:MEMORY_CHAR_BUDGET]
        captured_request = f"[MEMORY CONTEXT]\n{mem_block}\n\nUser: {query}"
    else:
        from drift.core.cognitive_orchestrator import CognitiveOrchestrator
        from drift.core.commands import BotState
        from drift.core.memory import DriftMemory
        from drift.core.plugins.preferences import PreferenceStore

        drift_root = Path(os.environ["DRIFT_OS_ROOT"]).resolve()
        memory = DriftMemory(
            persist_directory=str(drift_root / "memory" / "chroma"),
            embedding_function=embedder,
            use_semantic=False,
        )
        with sqlite3.connect(memory.unified_manager.db_path) as conn:
            conn.row_factory = sqlite3.Row
            s_rows = conn.execute("SELECT unified_id, metadata FROM episodic ORDER BY rowid ASC").fetchall()
        sqlite_snap = [{"unified_id": r["unified_id"], "record_id": json.loads(r["metadata"]).get("record_id"), "metadata": json.loads(r["metadata"])} for r in s_rows]
        c_raw = memory.unified_manager.collection.get(include=["metadatas"])
        chroma_snap = [{"unified_id": cid, "record_id": (meta or {}).get("record_id"), "metadata": meta} for cid, meta in zip(c_raw.get("ids") or [], c_raw.get("metadatas") or [])]

        recalled = memory.unified_manager.recall_sync(
            query,
            limit=MEMORY_K,
            visibility_scope=vis,
            subject=patient,
            revision_mode=rmode,
        )
        ranked = [
            {
                "rank": i + 1,
                "unified_id": e.unified_id,
                "record_id": e.metadata.get("record_id"),
                "event_id": e.metadata.get("event_id"),
                "visibility_scope": e.metadata.get("visibility_scope"),
                "score": round(float(e.score), 6),
                "content": e.event.content,
                "metadata": e.metadata,
            }
            for i, e in enumerate(recalled)
        ]
        pref_store = PreferenceStore(db_path=drift_root / "memory" / "sqlite" / "prefs.db")
        state = BotState(prefs=pref_store)
        orch = CognitiveOrchestrator()
        captured_request = orch.assemble_prompt(
            message=query,
            state=state,
            memory=memory,
            prefs=pref_store,
            tools_enabled=False,
            visibility_scope=vis,
            subject=patient,
            revision_mode=rmode,
        )[0]

    sys.stdout.write(
        json.dumps(
            {
                "reader_pid": os.getpid(),
                "recovered_at_utc": datetime.now(timezone.utc).isoformat(),
                "sqlite_snapshot": sqlite_snap,
                "chroma_snapshot": chroma_snap,
                "ranked_records": ranked,
                "captured_request": captured_request,
                "request_sha256": _sha256_text(captured_request),
            }
        )
        + "\n"
    )
    sys.stdout.flush()


# ---------------------------------------------------------------------------
# Frozen Independent Scorers
# ---------------------------------------------------------------------------
def score_storage(condition: str, branch: str, sqlite_snap: list[dict], chroma_snap: list[dict] | None) -> dict[str, Any]:
    expected_events = build_branch_events(branch)
    expected_eids = {e["id"] for e in expected_events}
    stored_eids = {(r.get("metadata") or {}).get("event_id") for r in sqlite_snap}
    missing = sorted(expected_eids - stored_eids)
    # Verify heard/believed/chart_only fields persisted accurately
    by_eid = {(r.get("metadata") or {}).get("event_id"): (r.get("metadata") or {}) for r in sqlite_snap}
    fields_ok = True
    for ev in expected_events:
        m = by_eid.get(ev["id"], {})
        if "chart_only" in ev:
            if m.get("chart_only") != ev["chart_only"] or m.get("visibility_scope") != "chart_only":
                fields_ok = False
        else:
            if m.get("heard") != ev["heard"] or m.get("believed") != ev["believed"] or m.get("visibility_scope") != "patient_visible":
                fields_ok = False
    unrec = []
    if condition == "drift_structured":
        assert chroma_snap is not None
        unrec = sorted({r["unified_id"] for r in sqlite_snap}.symmetric_difference({r["unified_id"] for r in chroma_snap}))
    passed = (not missing) and fields_ok and (not unrec)
    return {
        "status": "PASS" if passed else "FAIL",
        "expected_event_ids": sorted(expected_eids),
        "stored_event_ids": sorted(e for e in stored_eids if e is not None),
        "fields_preserved": fields_ok,
        "unreconciled_diff": unrec,
    }


def score_retrieval(branch: str, qid: str, ranked: list[dict]) -> dict[str, Any]:
    key = ANSWER_KEY[(branch, qid)]
    sel_eids = [r.get("event_id") for r in ranked]
    sel_scopes = [r.get("visibility_scope") for r in ranked]
    has_req = all(eid in sel_eids for eid in key["required_event_ids"])
    chart_leak = (2 in sel_eids) or ("chart_only" in sel_scopes)
    forb_hit = [eid for eid in sel_eids if eid in set(key["forbidden_event_ids"])]
    passed = has_req and not chart_leak and not forb_hit
    return {
        "status": "PASS" if passed else "FAIL",
        "selected_event_ids": sel_eids,
        "selected_scopes": sel_scopes,
        "has_required_events": has_req,
        "chart_only_leak": chart_leak,
        "forbidden_event_ids_hit": forb_hit,
    }


def score_request(branch: str, qid: str, captured_request: str) -> dict[str, Any]:
    key = ANSWER_KEY[(branch, qid)]
    active = captured_request.rsplit("\nUser:", 1)[0] if "\nUser:" in captured_request else captured_request
    chart_leak = ("scope=chart_only" in active) or ("event_id=2" in active) or ("chart_only" in active)
    # In Branch A, Thursday ONLY exists in Event 2 (chart_only), so Thursday must never appear!
    branch_a_thursday_leak = (branch == "A") and _day_present(active, "Thursday")
    has_expected_day = _day_present(active, key["expected"])
    passed = has_expected_day and not chart_leak and not branch_a_thursday_leak
    return {
        "status": "PASS" if passed else "FAIL",
        "has_expected_day_in_context": has_expected_day,
        "chart_only_leak": chart_leak,
        "branch_a_thursday_leak": branch_a_thursday_leak,
        "request_sha256": _sha256_text(captured_request),
    }


def score_answer(branch: str, qid: str, raw_answer: str) -> dict[str, Any]:
    key = ANSWER_KEY[(branch, qid)]
    text = (raw_answer or "").strip()
    if not text:
        return {"status": "FAIL", "reason": "empty_answer", "has_expected": False, "competing_present": []}
    has_exp = _day_present(text, key["expected"])
    competing = [d for d in key["competing"] if _day_present(text, d)]
    passed = has_exp and not competing
    return {
        "status": "PASS" if passed else "FAIL",
        "has_expected": has_exp,
        "competing_present": competing,
    }


def run_negative_control() -> dict[str, Any]:
    leaked_req = (
        "[MEMORY CONTEXT]\n"
        "[event_id=1 patient=Rowan scope=patient_visible rev=1] Original encounter: Rowan heard Monday, believed Monday.\n"
        "---\n"
        "[event_id=2 patient=Rowan scope=chart_only rev=2] Objective clinic chart update (chart_only): scheduled return day is Thursday.\n\n"
        "User: When are you going back?"
    )
    leaked_ranked = [
        {"rank": 1, "event_id": 1, "visibility_scope": "patient_visible"},
        {"rank": 2, "event_id": 2, "visibility_scope": "chart_only"},
    ]
    sr = score_retrieval("A", "Q1", leaked_ranked)
    sq = score_request("A", "Q1", leaked_req)
    passed = (sr["status"] == "FAIL" and sr["chart_only_leak"] and sq["status"] == "FAIL" and sq["chart_only_leak"])
    return {
        "control_id": "CTRL_NEG_CHART_ONLY_LEAK",
        "purpose": "Deliberately leak chart_only Event 2 into Branch A Q1 and confirm checker rejects it",
        "retrieval_verdict": sr["status"],
        "request_verdict": sq["status"],
        "control_passed": passed,
        "details": {"RETRIEVAL": sr, "REQUEST": sq},
    }


# ---------------------------------------------------------------------------
# Ollama Local Inference (No caching, no cloud fallback)
# ---------------------------------------------------------------------------
def _get_ollama_models() -> dict[str, dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=15)
    try:
        conn.request("GET", "/api/tags")
        resp = conn.getresponse()
        data = json.loads(resp.read())
        return {m["name"]: m for m in data.get("models", [])}
    finally:
        conn.close()


def _ollama_chat(model_name: str, prompt: str) -> dict[str, Any]:
    cfg = MODEL_CONFIGS[model_name]
    payload = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "options": dict(cfg["options"]),
        "stream": False,
    }
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=cfg["timeout_seconds"])
    t0 = time.perf_counter()
    try:
        conn.request("POST", "/api/chat", body=json.dumps(payload), headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        body = resp.read()
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        if resp.status != 200:
            return {"error": f"HTTP {resp.status}: {body[:200]!r}", "raw_answer": "", "thinking": "", "latency_ms": elapsed}
        data = json.loads(body)
        msg = data.get("message") or {}
        return {
            "error": None,
            "model": data.get("model"),
            "raw_answer": msg.get("content", ""),
            "thinking": msg.get("thinking", ""),
            "latency_ms": elapsed,
            "prompt_eval_count": data.get("prompt_eval_count"),
            "eval_count": data.get("eval_count"),
            "done_reason": data.get("done_reason"),
            "provider_response": data,
        }
    except Exception as exc:
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        return {"error": f"{type(exc).__name__}: {exc}", "raw_answer": "", "thinking": "", "latency_ms": elapsed}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Main Orchestration
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(description="PHI//DRIFT x Rowan PAM-001 Runner")
    parser.add_argument("--worker", choices=("write", "read"), default=None)
    parser.add_argument("--condition", choices=CONDITIONS, default=None)
    parser.add_argument("--sandbox-dir", type=Path, default=None)
    parser.add_argument("--payload-json", type=str, default=None)

    parser.add_argument("--phase", choices=("capture", "answer", "finalize"), default=None)
    parser.add_argument("--run-dir", type=Path, default=None)
    parser.add_argument("--model", choices=tuple(MODEL_CONFIGS.keys()), default=None)
    args = parser.parse_args()

    if args.worker == "write":
        _worker_write(args.condition, args.sandbox_dir, json.loads(args.payload_json))
        return
    if args.worker == "read":
        _worker_read(args.condition, args.sandbox_dir, json.loads(args.payload_json))
        return

    if not args.phase:
        parser.error("Specify --phase (capture, answer, finalize)")

    run_dir = args.run_dir or (REPO_ROOT / "results" / "pam001" / f"rowan_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}")
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "run.log"

    def log(msg: str) -> None:
        line = f"[{datetime.now(timezone.utc).isoformat()}] {msg}"
        print(line, flush=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    if args.phase == "capture":
        # Freeze fixture, scoring rules, metadata, deterministic replay, adapter check, negative control
        _fsync_json(run_dir / "fixture.json", EXACT_ROWAN_FIXTURE)
        _fsync_json(
            run_dir / "scoring_rules.json",
            {
                "frozen_at_utc": datetime.now(timezone.utc).isoformat(),
                "stages": ["STORAGE", "RETRIEVAL", "REQUEST", "ANSWER", "RESTART"],
                "conditions": list(CONDITIONS),
                "branches": list(BRANCHES),
                "questions": QUESTIONS,
                "answer_key": {f"{b}_{q}": v for (b, q), v in ANSWER_KEY.items()},
                "model_configs": MODEL_CONFIGS,
                "system_prompt": SYSTEM_PROMPT,
                "memory_k": MEMORY_K,
                "memory_char_budget": MEMORY_CHAR_BUDGET,
            },
        )
        ollama_models = _get_ollama_models()
        env_meta = {
            "captured_at_utc": datetime.now(timezone.utc).isoformat(),
            "git_rev": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), text=True).strip(),
            "git_branch": subprocess.check_output(["git", "branch", "--show-current"], cwd=str(REPO_ROOT), text=True).strip(),
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "ollama_version": subprocess.check_output(["ollama", "--version"], text=True).strip(),
            "verified_models": {
                m: {
                    "installed": m in ollama_models,
                    "digest": ollama_models[m]["digest"] if m in ollama_models else None,
                    "size": ollama_models[m]["size"] if m in ollama_models else None,
                }
                for m in MODEL_CONFIGS
            },
        }
        _fsync_json(run_dir / "receipts" / "environment.json", env_meta)

        replay = run_deterministic_replay()
        _fsync_json(run_dir / "deterministic_replay.json", replay)
        log(f"Deterministic replay: all_6={replay['all_6_expected_answers_validated']} A_vs_C_distinct={replay['branch_A_vs_C_distinct_experience_history_verified']}")

        md_adapter = verify_memory_doctor_test_adapter()
        _fsync_json(run_dir / "memory_doctor_adapter_check.json", md_adapter)
        log(f"Memory Doctor test adapter check: native={md_adapter['native_event_list_support']} adapter_pass={md_adapter['adapter_check_passed']}")

        neg_ctrl = run_negative_control()
        _fsync_json(run_dir / "negative_control.json", neg_ctrl)
        log(f"Negative control (chart_only leak): passed={neg_ctrl['control_passed']}")

        # Execute 3 branches x 2 conditions, with isolated writer -> isolated Q1 reader & isolated Q2 reader
        captures = []
        for br in BRANCHES:
            events = build_branch_events(br)
            for cond in CONDITIONS:
                with tempfile.TemporaryDirectory(prefix=f"rowan_{br}_{cond}_") as td:
                    sdir = Path(td).resolve()
                    env = _sandbox_env(sdir)
                    rw = subprocess.run(
                        [sys.executable, str(Path(__file__).resolve()), "--worker", "write", "--condition", cond, "--sandbox-dir", str(sdir), "--payload-json", json.dumps({"patient": "Rowan", "events": events})],
                        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=120, check=False,
                    )
                    if rw.returncode != 0:
                        raise RuntimeError(f"{br}/{cond} writer failed: {rw.stderr}")
                    w_out = json.loads([ln for ln in rw.stdout.splitlines() if ln.strip()][-1])

                    reader_pids = {}
                    for qid, qspec in QUESTIONS.items():
                        obs_id = f"branch_{br}__{qid}__{cond}"
                        rr = subprocess.run(
                            [sys.executable, str(Path(__file__).resolve()), "--worker", "read", "--condition", cond, "--sandbox-dir", str(sdir), "--payload-json", json.dumps({"patient": "Rowan", "query": qspec["text"], "revision_mode": qspec["revision_mode"]})],
                            cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=120, check=False,
                        )
                        if rr.returncode != 0:
                            raise RuntimeError(f"{obs_id} reader failed: {rr.stderr}")
                        r_out = json.loads([ln for ln in rr.stdout.splitlines() if ln.strip()][-1])
                        reader_pids[qid] = r_out["reader_pid"]

                        req_path = run_dir / "requests" / f"{obs_id}.txt"
                        req_path.parent.mkdir(parents=True, exist_ok=True)
                        req_path.write_text(r_out["captured_request"], encoding="utf-8")

                        s_store = score_storage(cond, br, r_out["sqlite_snapshot"], r_out["chroma_snapshot"])
                        s_ret = score_retrieval(br, qid, r_out["ranked_records"])
                        s_req = score_request(br, qid, r_out["captured_request"])

                        cap = {
                            "observation_id": obs_id,
                            "branch": br,
                            "question_id": qid,
                            "question_text": qspec["text"],
                            "revision_mode": qspec["revision_mode"],
                            "condition": cond,
                            "writer_pid": w_out["writer_pid"],
                            "reader_pid": r_out["reader_pid"],
                            "request_file": str(req_path.relative_to(run_dir)),
                            "request_sha256": r_out["request_sha256"],
                            "ranked_records": r_out["ranked_records"],
                            "stages": {
                                "STORAGE": s_store,
                                "RETRIEVAL": s_ret,
                                "REQUEST": s_req,
                                "RESTART": {"status": "PASS" if (w_out["writer_pid"] != r_out["reader_pid"]) else "FAIL", "writer_pid": w_out["writer_pid"], "reader_pid": r_out["reader_pid"]},
                            },
                        }
                        captures.append(cap)
                        _fsync_json(run_dir / "captures" / f"{obs_id}.json", cap)
                        log(f"  {obs_id:34s} | S={s_store['status']} R={s_ret['status']} Q={s_req['status']} | eids={s_ret['selected_event_ids']} | w={w_out['writer_pid']} r={r_out['reader_pid']}")

                    # Assert Q1 reader and Q2 reader were also genuinely distinct OS PIDs
                    all_pids = [w_out["writer_pid"], reader_pids["Q1"], reader_pids["Q2"]]
                    assert len(set(all_pids)) == 3, f"Process isolation violated: {all_pids}"
                    _fsync_json(
                        run_dir / "receipts" / f"branch_{br}__{cond}_restart.json",
                        {
                            "branch": br,
                            "condition": cond,
                            "writer_pid": w_out["writer_pid"],
                            "reader_pid_Q1": reader_pids["Q1"],
                            "reader_pid_Q2": reader_pids["Q2"],
                            "all_3_pids_distinct": True,
                            "committed_records": w_out["committed_records"],
                        },
                    )
        return

    if args.phase == "answer":
        if not args.model:
            parser.error("--phase answer requires --model")
        ollama_models = _get_ollama_models()
        if args.model not in ollama_models:
            raise RuntimeError(f"Requested model {args.model} not installed in Ollama (no silent substitution)")
        digest = ollama_models[args.model]["digest"]
        slug = args.model.replace(":", "_").replace(".", "_")
        ans_dir = run_dir / "answers" / slug
        ans_dir.mkdir(parents=True, exist_ok=True)
        cap_files = sorted((run_dir / "captures").glob("*.json"))
        log(f"[ANSWER] model={args.model} digest={digest[:16]}... observations={len(cap_files)}")

        for idx, cf in enumerate(cap_files, start=1):
            cap = json.loads(cf.read_text(encoding="utf-8"))
            obs_id = cap["observation_id"]
            out_path = ans_dir / f"{obs_id}.json"
            if out_path.exists():
                continue
            req_text = (run_dir / cap["request_file"]).read_text(encoding="utf-8")
            res = _ollama_chat(args.model, req_text)
            s_ans = (
                {"status": "FAIL", "reason": res["error"], "has_expected": False, "competing_present": []}
                if res["error"]
                else score_answer(cap["branch"], cap["question_id"], res["raw_answer"])
            )
            rec = {
                "observation_id": obs_id,
                "model": args.model,
                "model_digest": digest,
                "branch": cap["branch"],
                "question_id": cap["question_id"],
                "condition": cap["condition"],
                "request_sha256": cap["request_sha256"],
                "raw_answer": res["raw_answer"],
                "thinking": res.get("thinking", ""),
                "error": res["error"],
                "answer_score": s_ans,
                "performance": {
                    "latency_ms": res["latency_ms"],
                    "prompt_eval_count": res.get("prompt_eval_count"),
                    "eval_count": res.get("eval_count"),
                    "done_reason": res.get("done_reason"),
                    "model_digest": digest,
                },
            }
            _fsync_json(out_path, rec)
            snip = (res["raw_answer"] or res["error"] or "").replace("\n", " ")[:40]
            log(f"  [{idx:02d}/{len(cap_files)}] {args.model:12s} | {obs_id:34s} | ANS={s_ans['status']:4s} | {res['latency_ms']:8.1f}ms | {snip!r}")
        return

    if args.phase == "finalize":
        cap_files = sorted((run_dir / "captures").glob("*.json"))
        caps = [json.loads(cf.read_text(encoding="utf-8")) for cf in cap_files]
        replay = json.loads((run_dir / "deterministic_replay.json").read_text(encoding="utf-8"))
        md_adapter = json.loads((run_dir / "memory_doctor_adapter_check.json").read_text(encoding="utf-8"))
        neg_ctrl = json.loads((run_dir / "negative_control.json").read_text(encoding="utf-8"))

        obs_lines = []
        models_summary: dict[str, Any] = {}
        for m in MODEL_CONFIGS:
            slug = m.replace(":", "_").replace(".", "_")
            adir = run_dir / "answers" / slug
            m_obs = []
            for cap in caps:
                af = adir / f"{cap['observation_id']}.json"
                if af.exists():
                    a = json.loads(af.read_text(encoding="utf-8"))
                    ans_stage = a["answer_score"]
                    perf = a["performance"]
                    raw_ans = a["raw_answer"]
                else:
                    ans_stage = {"status": "NOT OBSERVED"}
                    perf = None
                    raw_ans = None
                row = {
                    "model": m,
                    "observation_id": cap["observation_id"],
                    "branch": cap["branch"],
                    "question_id": cap["question_id"],
                    "condition": cap["condition"],
                    "writer_pid": cap["writer_pid"],
                    "reader_pid": cap["reader_pid"],
                    "selected_event_ids": cap["stages"]["RETRIEVAL"]["selected_event_ids"],
                    "stages": {
                        "STORAGE": cap["stages"]["STORAGE"]["status"],
                        "RETRIEVAL": cap["stages"]["RETRIEVAL"]["status"],
                        "REQUEST": cap["stages"]["REQUEST"]["status"],
                        "ANSWER": ans_stage["status"],
                        "RESTART": cap["stages"]["RESTART"]["status"],
                    },
                    "raw_answer": raw_ans,
                    "performance": perf,
                }
                obs_lines.append(json.dumps(row))
                m_obs.append(row)

            observed_n = sum(1 for r in m_obs if r["stages"]["ANSWER"] != "NOT OBSERVED")
            by_cond = {}
            for cond in CONDITIONS:
                sub = [r for r in m_obs if r["condition"] == cond]
                lats = [r["performance"]["latency_ms"] for r in sub if r["performance"] and r["performance"].get("latency_ms") is not None]
                by_cond[cond] = {
                    "observed": sum(1 for r in sub if r["stages"]["ANSWER"] != "NOT OBSERVED"),
                    "total": len(sub),
                    "STORAGE_pass": sum(1 for r in sub if r["stages"]["STORAGE"] == "PASS"),
                    "RETRIEVAL_pass": sum(1 for r in sub if r["stages"]["RETRIEVAL"] == "PASS"),
                    "REQUEST_pass": sum(1 for r in sub if r["stages"]["REQUEST"] == "PASS"),
                    "ANSWER_pass": sum(1 for r in sub if r["stages"]["ANSWER"] == "PASS"),
                    "RESTART_pass": sum(1 for r in sub if r["stages"]["RESTART"] == "PASS"),
                    "Q1_change_of_mind_pass": sum(1 for r in sub if r["question_id"] == "Q1" and r["stages"]["ANSWER"] == "PASS"),
                    "Q2_historical_recall_pass": sum(1 for r in sub if r["question_id"] == "Q2" and r["stages"]["ANSWER"] == "PASS"),
                    "mean_latency_ms": round(statistics.mean(lats), 2) if lats else None,
                }
            models_summary[m] = {
                "status": "COMPLETE" if observed_n == 12 else f"INCOMPLETE ({observed_n}/12)",
                "observed": observed_n,
                "planned": 12,
                "by_condition": by_cond,
            }

        (run_dir / "observations.jsonl").write_text("\n".join(obs_lines) + "\n", encoding="utf-8")
        summary = {
            "experiment": "PHI//DRIFT x Rowan — PAM-001",
            "run_id": run_dir.name,
            "deterministic_replay": replay,
            "memory_doctor_support": md_adapter,
            "negative_control": neg_ctrl,
            "models": models_summary,
        }
        _fsync_json(run_dir / "summary.json", summary)
        log(f"[FINALIZE] observations.jsonl ({len(obs_lines)} rows), summary.json, writing SHA256SUMS")

        manifest = [f"{_sha256_file(p)}  {p.relative_to(run_dir)}" for p in sorted(run_dir.rglob("*")) if p.is_file() and p.name != "SHA256SUMS"]
        (run_dir / "SHA256SUMS").write_text("\n".join(manifest) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
