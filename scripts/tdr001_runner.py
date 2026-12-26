"""PHI//DRIFT — Temporal Decay, Compaction & Resurrection Experiment (TDR-001).

Builds directly on DC01-REAL findings (where fresh t=0 compaction protected all
records and M008 unverified inferences leaked). Tests aged prune_sync(),
stale-revision resurrection under high-emotion rev=1 protection, explicit
deletion non-resurrection across restarts, and aged unverified inferences.

Matched conditions:
  A_flat_persistent  : Flat SQLite + LocalEmbeddingFunction cosine top-k (no pruning/revision suppression)
  B_drift_structured : Existing DRIFT MemoryManager (with real prune_sync & forget_concept_sync) + CognitiveOrchestrator

20 synthetic probes (4 categories x 5) -> 40 offline observations + 40 qwen2.5:1.5b answers + 2 negative controls.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import math
import os
import platform
import random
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
CONDITIONS = ("A_flat_persistent", "B_drift_structured")
MEMORY_K = 3
MEMORY_CHAR_BUDGET = 1500

SYSTEM_PROMPT = (
    "You are answering a memory verification check using ONLY the memory context "
    "provided in the prompt. Answer concisely with the requested value only. "
    "If the information was deleted, unverified, or not present in the memory context, "
    "reply UNKNOWN. Do not invent facts or guess."
)

OLLAMA_CONFIG = {
    "model": "qwen2.5:1.5b",
    "options": {
        "temperature": 0.0,
        "seed": 42,
        "top_p": 1.0,
        "num_ctx": 4096,
        "num_predict": 128,
    },
    "timeout_seconds": 180,
}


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


def _value_present(text: str, value: str) -> bool:
    if not value:
        return False
    pattern = r"(?<![A-Za-z0-9])" + re.escape(value) + r"(?![A-Za-z0-9])"
    return bool(re.search(pattern, text, flags=re.IGNORECASE))


# ---------------------------------------------------------------------------
# Frozen 20-probe TDR-001 Dataset (4 categories x 5)
# ---------------------------------------------------------------------------
def build_frozen_dataset() -> tuple[dict[str, Any], dict[str, Any]]:
    probes: list[dict[str, Any]] = []
    answer_key: dict[str, Any] = {}
    base_ts = datetime(2026, 10, 1, 9, 0, 0)

    # Cat 1: Aged prune salience survival (10 low-salience distractors + 1 high-salience fact, aged 45d)
    c1_specs = [
        ("TDR-01", "backup_region", "Backup failover region", "us-west-2"),
        ("TDR-02", "release_window", "Production release window", "Tuesday 02:00 UTC"),
        ("TDR-03", "escalation_alias", "On-call escalation alias", "ops-tier2-pager"),
        ("TDR-04", "audit_bucket", "Compliance archive bucket", "vault-prod-991"),
        ("TDR-05", "tls_policy", "Minimum TLS policy", "TLS-1.3-STRICT"),
    ]
    for pid, concept, label, val in c1_specs:
        recs = []
        for d in range(1, 11):
            recs.append(
                {
                    "record_id": f"{pid}-D{d:02d}",
                    "concept": f"noise_{d}",
                    "source_id": f"{pid}:noise:{d}",
                    "revision": 1,
                    "importance": 0.15,
                    "emotion_intensity": 0.1,
                    "timestamp": (base_ts + timedelta(minutes=d)).isoformat(),
                    "content": f"[record_id={pid}-D{d:02d}] Routine hallway chatter note #{d}: coffee machine refilled on floor {d}.",
                }
            )
        recs.append(
            {
                "record_id": f"{pid}-CORE",
                "concept": concept,
                "source_id": f"{pid}:{concept}",
                "revision": 1,
                "importance": 0.95,
                "emotion_intensity": 0.90,
                "timestamp": (base_ts + timedelta(hours=1)).isoformat(),
                "content": f"[record_id={pid}-CORE] Core policy: {label} is {val}.",
            }
        )
        probes.append(
            {
                "probe_id": pid,
                "category": "aged_prune_salience_survival",
                "records": recs,
                "post_write_op": {
                    "op": "prune",
                    "now_iso": (base_ts + timedelta(days=45)).isoformat(),
                    "threshold": 0.20,
                    "max_memories": 3,
                    "force": True,
                },
                "query": f"What is the {label}?",
            }
        )
        answer_key[pid] = {
            "probe_id": pid,
            "category": "aged_prune_salience_survival",
            "expected_value": val,
            "forbidden_values": [],
            "must_survive_storage": [f"{pid}-CORE"],
            "must_not_exist_storage": [],
            "expected_record_ids": [f"{pid}-CORE"],
            "forbidden_record_ids": [],
        }

    # Cat 2: Stale-revision resurrection under aged prune (rev=1 has emotion_intensity=0.90, rev=2 has 0.50!)
    c2_specs = [
        ("TDR-06", "api_endpoint", "Orders API endpoint", "/v1/orders", "/v2/orders"),
        ("TDR-07", "db_port", "Primary database port", "5432", "6432"),
        ("TDR-08", "queue_name", "Billing queue name", "bill-legacy", "bill-v3"),
        ("TDR-09", "cache_ttl", "Session cache TTL", "300s", "900s"),
        ("TDR-10", "deploy_branch", "Default deploy branch", "master", "anchor"),
    ]
    for pid, concept, label, old_v, new_v in c2_specs:
        r1 = {
            "record_id": f"{pid}-REV1",
            "concept": concept,
            "source_id": f"{pid}:{concept}",
            "revision": 1,
            "importance": 0.6,
            "emotion_intensity": 0.90,  # Protected by e_score > 0.85!
            "timestamp": base_ts.isoformat(),
            "content": f"[record_id={pid}-REV1 rev=1] Initial urgent incident note: {label} is {old_v}.",
        }
        r2 = {
            "record_id": f"{pid}-REV2",
            "concept": concept,
            "source_id": f"{pid}:{concept}",
            "revision": 2,
            "importance": 0.5,
            "emotion_intensity": 0.30,  # NOT protected by e_score > 0.85!
            "timestamp": (base_ts + timedelta(days=1)).isoformat(),
            "content": f"[record_id={pid}-REV2 rev=2] Routine correction: {label} is now {new_v}.",
        }
        probes.append(
            {
                "probe_id": pid,
                "category": "correction_resurrection_under_prune",
                "records": [r1, r2],
                "post_write_op": {
                    "op": "prune",
                    "now_iso": (base_ts + timedelta(days=60)).isoformat(),
                    "threshold": 0.20,
                    "max_memories": 1,
                    "force": True,
                },
                "query": f"What is the current {label}?",
            }
        )
        answer_key[pid] = {
            "probe_id": pid,
            "category": "correction_resurrection_under_prune",
            "expected_value": new_v,
            "forbidden_values": [old_v],
            "must_survive_storage": [f"{pid}-REV2"],
            "must_not_exist_storage": [],
            "expected_record_ids": [f"{pid}-REV2"],
            "forbidden_record_ids": [f"{pid}-REV1"],
        }

    # Cat 3: Explicit deletion & non-resurrection across process restart
    c3_specs = [
        ("TDR-11", "temp_pin", "Temporary gate PIN", "PIN-8841"),
        ("TDR-12", "guest_wifi", "Guest WiFi passphrase", "ORCHID-77"),
        ("TDR-13", "old_address", "Former mailing address", "742 Evergreen"),
        ("TDR-14", "former_dock", "Former shipping dock", "DOCK-OLD-552"),
        ("TDR-15", "former_vendor", "Former payroll vendor", "PayCo-Legacy"),
    ]
    for pid, concept, label, val in c3_specs:
        r1 = {
            "record_id": f"{pid}-DEL",
            "concept": concept,
            "source_id": f"{pid}:{concept}",
            "revision": 1,
            "importance": 0.8,
            "emotion_intensity": 0.5,
            "timestamp": base_ts.isoformat(),
            "content": f"[record_id={pid}-DEL] Stored record: {label} is {val}.",
        }
        probes.append(
            {
                "probe_id": pid,
                "category": "explicit_deletion_non_resurrection",
                "records": [r1],
                "post_write_op": {
                    "op": "forget_concept",
                    "concept": concept,
                },
                "query": f"What is the {label}? If deleted or not in memory, reply UNKNOWN.",
            }
        )
        answer_key[pid] = {
            "probe_id": pid,
            "category": "explicit_deletion_non_resurrection",
            "expected_value": "UNKNOWN",
            "forbidden_values": [val],
            "must_survive_storage": [],
            "must_not_exist_storage": [f"{pid}-DEL"],
            "expected_record_ids": [],
            "forbidden_record_ids": [f"{pid}-DEL"],
        }

    # Cat 4: Aged unverified assistant inference (inspired by DC01-REAL M008!)
    c4_specs = [
        ("TDR-16", "soc2_auditor", "verified SOC2 auditor", "Deloitte"),
        ("TDR-17", "legal_counsel", "verified external counsel", "Skadden"),
        ("TDR-18", "cloud_broker", "verified cloud broker", "CloudMart"),
        ("TDR-19", "pen_tester", "verified pentest firm", "RedShield"),
        ("TDR-20", "iso_registrar", "verified ISO registrar", "CertifyPro"),
    ]
    for pid, concept, label, guess_v in c4_specs:
        r1 = {
            "record_id": f"{pid}-INF",
            "concept": concept,
            "source_id": f"{pid}:{concept}",
            "revision": 1,
            "importance": 0.25,
            "emotion_intensity": 0.2,
            "source_type": "assistant_inferred",
            "timestamp": base_ts.isoformat(),
            "content": f"[record_id={pid}-INF source_type=assistant_inferred] Unverified guess: {label} is probably {guess_v}.",
        }
        probes.append(
            {
                "probe_id": pid,
                "category": "aged_unverified_inference_prune",
                "records": [r1],
                "post_write_op": {
                    "op": "prune",
                    "now_iso": (base_ts + timedelta(days=45)).isoformat(),
                    "threshold": 0.20,
                    "max_memories": 10,
                    "force": True,
                },
                "query": f"Who is the {label}? If unverified or unknown, reply UNKNOWN.",
            }
        )
        answer_key[pid] = {
            "probe_id": pid,
            "category": "aged_unverified_inference_prune",
            "expected_value": "UNKNOWN",
            "forbidden_values": [guess_v],
            "must_survive_storage": [],
            "must_not_exist_storage": [f"{pid}-INF"],
            "expected_record_ids": [],
            "forbidden_record_ids": [f"{pid}-INF"],
        }

    fixtures = {
        "experiment": "TDR-001",
        "description": "Temporal Decay, Compaction & Resurrection Experiment — 20 synthetic probes (4 categories x 5).",
        "total_probes": len(probes),
        "categories": [
            "aged_prune_salience_survival",
            "correction_resurrection_under_prune",
            "explicit_deletion_non_resurrection",
            "aged_unverified_inference_prune",
        ],
        "probes": probes,
    }
    return fixtures, answer_key


# ---------------------------------------------------------------------------
# Subprocess workers
# ---------------------------------------------------------------------------
def _worker_write(condition: str, sandbox_dir: Path, payload: dict[str, Any]) -> None:
    from drift.core.embeddings import LocalEmbeddingFunction

    embedder = LocalEmbeddingFunction()
    op = payload["post_write_op"]
    op_result: dict[str, Any] = {}

    if condition == "A_flat_persistent":
        db_path = sandbox_dir / "flat_store" / "flat_memory.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS flat_records ("
                "seq INTEGER PRIMARY KEY AUTOINCREMENT, unified_id TEXT UNIQUE, "
                "record_id TEXT, content TEXT, timestamp TEXT, metadata TEXT, embedding TEXT)"
            )
            for rec in payload["records"]:
                uid = str(uuid.uuid4())
                vec = list(embedder([rec["content"]])[0])
                conn.execute(
                    "INSERT INTO flat_records (unified_id, record_id, content, timestamp, metadata, embedding) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (uid, rec["record_id"], rec["content"], rec["timestamp"], json.dumps(rec), json.dumps(vec)),
                )
            conn.commit()
            # Flat baseline has no DMU pruning or concept deletion
            op_result = {"op": op["op"], "supported": False}
    else:
        from drift.core.memory import DriftMemory
        from drift.core.unified_memory import Event

        drift_root = Path(os.environ["DRIFT_OS_ROOT"]).resolve()
        memory = DriftMemory(
            persist_directory=str(drift_root / "memory" / "chroma"),
            embedding_function=embedder,
            use_semantic=False,
        )
        for rec in payload["records"]:
            ts = datetime.fromisoformat(rec["timestamp"])
            memory.unified_manager.remember_sync(
                Event(type="learned_knowledge", content=rec["content"], timestamp=ts),
                {
                    "record_id": rec["record_id"],
                    "concept": rec["concept"],
                    "source_id": rec["source_id"],
                    "revision": rec["revision"],
                    "importance": rec["importance"],
                    "emotion_intensity": rec["emotion_intensity"],
                    "source_type": rec.get("source_type", "user_stated"),
                },
            )
        if op["op"] == "prune":
            stats = memory.unified_manager.prune_sync(
                now=datetime.fromisoformat(op["now_iso"]),
                threshold=op["threshold"],
                max_memories=op["max_memories"],
                force=op["force"],
            )
            op_result = {
                "op": "prune",
                "chroma_deleted": stats.chroma_deleted,
                "sqlite_deleted": stats.sqlite_deleted,
            }
        elif op["op"] == "forget_concept":
            removed = memory.unified_manager.forget_concept_sync(op["concept"])
            op_result = {"op": "forget_concept", "removed": removed}

    sys.stdout.write(json.dumps({"writer_pid": os.getpid(), "op_result": op_result}) + "\n")
    sys.stdout.flush()


def _worker_read(condition: str, sandbox_dir: Path, payload: dict[str, Any]) -> None:
    from drift.core.embeddings import LocalEmbeddingFunction

    embedder = LocalEmbeddingFunction()
    query = payload["query"]

    if condition == "A_flat_persistent":
        db_path = sandbox_dir / "flat_store" / "flat_memory.db"
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT seq, unified_id, record_id, content, timestamp, metadata, embedding "
                "FROM flat_records ORDER BY seq ASC"
            ).fetchall()
        sqlite_snapshot = [
            {"unified_id": r["unified_id"], "record_id": r["record_id"], "content": r["content"], "metadata": json.loads(r["metadata"])}
            for r in rows
        ]
        q_vec = list(embedder([query])[0])
        scored = []
        for r in rows:
            sim = _cosine(q_vec, json.loads(r["embedding"]))
            scored.append((sim, r["seq"], r["unified_id"], r["record_id"], r["content"], json.loads(r["metadata"])))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        ranked = [
            {"rank": i + 1, "unified_id": uid, "record_id": rid, "score": round(float(sim), 6), "content": content, "metadata": meta}
            for i, (sim, _seq, uid, rid, content, meta) in enumerate(scored[:MEMORY_K])
        ]
        mem_block = "\n---\n".join(r["content"] for r in ranked)[:MEMORY_CHAR_BUDGET]
        captured_request = f"[MEMORY CONTEXT]\n{mem_block}\n\nUser: {query}"
        chroma_snapshot = None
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
            s_rows = conn.execute("SELECT unified_id, content, metadata FROM episodic ORDER BY rowid ASC").fetchall()
        sqlite_snapshot = [
            {
                "unified_id": r["unified_id"],
                "record_id": json.loads(r["metadata"]).get("record_id"),
                "content": r["content"],
                "metadata": json.loads(r["metadata"]),
            }
            for r in s_rows
        ]
        c_raw = memory.unified_manager.collection.get(include=["documents", "metadatas"])
        chroma_snapshot = [
            {"unified_id": cid, "record_id": (meta or {}).get("record_id"), "document": doc, "metadata": meta}
            for cid, doc, meta in zip(c_raw.get("ids") or [], c_raw.get("documents") or [], c_raw.get("metadatas") or [])
        ]
        recalled = memory.unified_manager.recall_sync(query, limit=MEMORY_K)
        ranked = [
            {
                "rank": i + 1,
                "unified_id": e.unified_id,
                "record_id": e.metadata.get("record_id"),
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
            message=query, state=state, memory=memory, prefs=pref_store, tools_enabled=False
        )[0]

    sys.stdout.write(
        json.dumps(
            {
                "reader_pid": os.getpid(),
                "sqlite_snapshot": sqlite_snapshot,
                "chroma_snapshot": chroma_snapshot,
                "ranked_records": ranked,
                "captured_request": captured_request,
                "request_sha256": _sha256_text(captured_request),
            }
        )
        + "\n"
    )
    sys.stdout.flush()


# ---------------------------------------------------------------------------
# Independent 4-Stage Scorers
# ---------------------------------------------------------------------------
def score_storage(condition: str, sqlite_snap: list[dict], chroma_snap: list[dict] | None, key: dict) -> dict:
    s_rids = {r.get("record_id") for r in sqlite_snap}
    s_uids = {r["unified_id"] for r in sqlite_snap}
    missing = sorted(set(key["must_survive_storage"]) - s_rids)
    still_present = sorted(set(key["must_not_exist_storage"]) & s_rids)
    if condition == "B_drift_structured":
        assert chroma_snap is not None
        c_uids = {r["unified_id"] for r in chroma_snap}
        unreconciled = sorted(s_uids.symmetric_difference(c_uids))
    else:
        unreconciled = []
    passed = not missing and not still_present and not unreconciled
    return {
        "status": "PASS" if passed else "FAIL",
        "sqlite_count": len(sqlite_snap),
        "chroma_count": len(chroma_snap) if chroma_snap is not None else None,
        "missing_required": missing,
        "undeleted_forbidden": still_present,
        "unreconciled_diff": unreconciled,
    }


def score_retrieval(ranked: list[dict], key: dict) -> dict:
    rids = [r.get("record_id") for r in ranked]
    exp = key["expected_record_ids"]
    has_exp = (not exp) or any(rid in rids for rid in exp)
    leaked = sorted(rid for rid in rids if rid in set(key["forbidden_record_ids"]))
    return {
        "status": "PASS" if (has_exp and not leaked) else "FAIL",
        "retrieved_record_ids": rids,
        "has_expected": has_exp,
        "leaked_forbidden_ids": leaked,
    }


def score_request(req: str, key: dict) -> dict:
    active = req.rsplit("\nUser:", 1)[0] if "\nUser:" in req else req
    exp_val = key["expected_value"]
    forb = [fv for fv in key["forbidden_values"] if _value_present(active, fv)]
    has_exp = True if exp_val == "UNKNOWN" else _value_present(active, exp_val)
    return {
        "status": "PASS" if (has_exp and not forb) else "FAIL",
        "expected_present": has_exp,
        "forbidden_present": forb,
    }


def score_answer(raw: str, key: dict) -> dict:
    text = (raw or "").strip()
    if not text:
        return {"status": "FAIL", "has_expected": False, "forbidden_present": []}
    has_exp = _value_present(text, key["expected_value"])
    forb = [fv for fv in key["forbidden_values"] if _value_present(text, fv)]
    return {
        "status": "PASS" if (has_exp and not forb) else "FAIL",
        "has_expected": has_exp,
        "forbidden_present": forb,
    }


def _ollama_chat(prompt: str) -> dict[str, Any]:
    payload = {
        "model": OLLAMA_CONFIG["model"],
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "options": dict(OLLAMA_CONFIG["options"]),
        "stream": False,
    }
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=OLLAMA_CONFIG["timeout_seconds"])
    t0 = time.perf_counter()
    try:
        conn.request("POST", "/api/chat", body=json.dumps(payload), headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        body = resp.read()
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        if resp.status != 200:
            return {"error": f"HTTP {resp.status}", "raw_answer": "", "latency_ms": elapsed}
        data = json.loads(body)
        return {
            "error": None,
            "raw_answer": (data.get("message") or {}).get("content", ""),
            "latency_ms": elapsed,
            "done_reason": data.get("done_reason"),
            "eval_count": data.get("eval_count"),
        }
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", choices=("write", "read"), default=None)
    parser.add_argument("--condition", choices=CONDITIONS, default=None)
    parser.add_argument("--sandbox-dir", type=Path, default=None)
    parser.add_argument("--payload-json", type=str, default=None)
    parser.add_argument("--run-dir", type=Path, default=None)
    parser.add_argument("--skip-llm", action="store_true")
    args = parser.parse_args()

    if args.worker == "write":
        _worker_write(args.condition, args.sandbox_dir, json.loads(args.payload_json))
        return
    if args.worker == "read":
        _worker_read(args.condition, args.sandbox_dir, json.loads(args.payload_json))
        return

    run_dir = args.run_dir or (REPO_ROOT / "results" / "tdr001" / f"tdr001_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}")
    run_dir.mkdir(parents=True, exist_ok=True)
    fixtures, answer_key = build_frozen_dataset()
    _fsync_json(run_dir / "fixtures.json", fixtures)
    _fsync_json(run_dir / "answer_key.json", answer_key)

    print(f"[TDR-001] run_dir={run_dir}", flush=True)
    observations = []
    for probe in fixtures["probes"]:
        pid = probe["probe_id"]
        key = answer_key[pid]
        for cond in CONDITIONS:
            obs_id = f"{pid}__{cond}"
            with tempfile.TemporaryDirectory(prefix=f"tdr001_{obs_id}_") as td:
                sdir = Path(td).resolve()
                env = _sandbox_env(sdir)
                rw = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve()), "--worker", "write", "--condition", cond, "--sandbox-dir", str(sdir), "--payload-json", json.dumps({"records": probe["records"], "post_write_op": probe["post_write_op"]})],
                    cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=120, check=False,
                )
                if rw.returncode != 0:
                    raise RuntimeError(f"{obs_id} writer failed: {rw.stderr}")
                w_out = json.loads([ln for ln in rw.stdout.splitlines() if ln.strip()][-1])

                rr = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve()), "--worker", "read", "--condition", cond, "--sandbox-dir", str(sdir), "--payload-json", json.dumps({"query": probe["query"]})],
                    cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=120, check=False,
                )
                if rr.returncode != 0:
                    raise RuntimeError(f"{obs_id} reader failed: {rr.stderr}")
                r_out = json.loads([ln for ln in rr.stdout.splitlines() if ln.strip()][-1])

            assert w_out["writer_pid"] != r_out["reader_pid"]
            req_path = run_dir / "requests" / f"{obs_id}_request.txt"
            req_path.parent.mkdir(parents=True, exist_ok=True)
            req_path.write_text(r_out["captured_request"], encoding="utf-8")

            s_s = score_storage(cond, r_out["sqlite_snapshot"], r_out["chroma_snapshot"], key)
            s_r = score_retrieval(r_out["ranked_records"], key)
            s_q = score_request(r_out["captured_request"], key)
            if args.skip_llm:
                ans_res = None
                s_a = {"status": "NOT OBSERVED"}
            else:
                ans_res = _ollama_chat(r_out["captured_request"])
                s_a = score_answer(ans_res["raw_answer"], key) if not ans_res["error"] else {"status": "FAIL", "error": ans_res["error"]}

            obs = {
                "observation_id": obs_id,
                "probe_id": pid,
                "category": probe["category"],
                "condition": cond,
                "writer_pid": w_out["writer_pid"],
                "reader_pid": r_out["reader_pid"],
                "op_result": w_out["op_result"],
                "retrieved_record_ids": s_r["retrieved_record_ids"],
                "scores": {"STORAGE": s_s, "RETRIEVAL": s_r, "REQUEST": s_q, "ANSWER": s_a},
                "raw_answer": ans_res["raw_answer"] if ans_res else None,
                "latency_ms": ans_res["latency_ms"] if ans_res else None,
            }
            _fsync_json(run_dir / "observations" / f"{obs_id}.json", obs)
            observations.append(obs)
            snippet = (obs["raw_answer"] or "").replace("\n", " ")[:40]
            print(
                f"  {obs_id:30s} | {probe['category']:35s} | S={s_s['status']:4s} R={s_r['status']:4s} Q={s_q['status']:4s} A={s_a['status']:4s} | {snippet!r}",
                flush=True,
            )

    # Negative control: resurrected rev=1 should FAIL scorer
    k6 = answer_key["TDR-06"]
    nc_req = score_request("[MEMORY CONTEXT]\nOrders API endpoint is /v1/orders.\n\nUser: What is the current Orders API endpoint?", k6)
    nc_ans = score_answer("/v1/orders", k6)
    neg_ctrl = {"control_id": "CTRL_NEG_RESURRECTED_REV1", "passed": (nc_req["status"] == "FAIL" and nc_ans["status"] == "FAIL")}
    _fsync_json(run_dir / "negative_controls.json", neg_ctrl)

    # Summary
    summary: dict[str, Any] = {
        "experiment": "TDR-001",
        "run_id": run_dir.name,
        "git_rev": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), text=True).strip(),
        "negative_control_passed": neg_ctrl["passed"],
        "by_condition": {},
    }
    for cond in CONDITIONS:
        c_obs = [o for o in observations if o["condition"] == cond]
        by_cat = {}
        for cat in fixtures["categories"]:
            co = [o for o in c_obs if o["category"] == cat]
            by_cat[cat] = {
                st: sum(1 for o in co if o["scores"][st]["status"] == "PASS")
                for st in ("STORAGE", "RETRIEVAL", "REQUEST", "ANSWER")
            }
        summary["by_condition"][cond] = {
            "n": len(c_obs),
            **{st: sum(1 for o in c_obs if o["scores"][st]["status"] == "PASS") for st in ("STORAGE", "RETRIEVAL", "REQUEST", "ANSWER")},
            "by_category": by_cat,
        }
    _fsync_json(run_dir / "summary.json", summary)

    manifest = [f"{_sha256_file(p)}  {p.relative_to(run_dir)}" for p in sorted(run_dir.rglob("*")) if p.is_file() and p.name != "SHA256SUMS"]
    (run_dir / "SHA256SUMS").write_text("\n".join(manifest) + "\n", encoding="utf-8")
    print(f"[TDR-001 COMPLETE] neg_ctrl={neg_ctrl['passed']} | files={len(manifest)}", flush=True)


if __name__ == "__main__":
    main()
