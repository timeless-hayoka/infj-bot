"""PHI//DRIFT — Longitudinal & Cross-Perspective Stress Dataset (PAM-003).

30 fresh synthetic probes across 6 hard categories (5 each) -> 60 paired observations
(A_flat_persistent vs B_drift_structured) + qwen2.5:1.5b cohort + 2 negative controls + SHA-256 manifest.

Categories:
  1. longitudinal_4step_belief_chain   : 4 separate writer processes (rev 1->2->3->4) + 5th reader process
  2. historical_chain_earliest_belief  : 3-step belief chain queried via revision_mode="historical"
  3. multi_patient_scale_isolation     : 5 patients x 4 mixed records (20 records/DB), subject + visibility_scope
  4. prune_plus_perspective_isolation  : aged prune_sync + high-emotion rev=1 + active rev=2 + uncommunicated chart rev=3
  5. conflicting_chart_settled_patient : chart_only has equal-rev conflict while patient_visible is settled
  6. dual_query_same_restart_pair      : same DB queried as BOTH patient_visible AND chart_only after restart
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import math
import os
import re
import sqlite3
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
    "You are answering a perspective-aware memory check using ONLY the memory context "
    "provided in the prompt. Answer concisely with the requested value only. "
    "If the answer is unknown, unverified, or not present in the memory context, "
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


def _sandbox_env(sandbox_dir: Path, embedder_mode: str = "semantic") -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(REPO_ROOT),
            "DRIFT_OS_ROOT": str(sandbox_dir / "drift_os"),
            "INFJ_DATA_DIR": str(sandbox_dir / "infj_data"),
            "DRIFT_USE_LOCAL_EMBEDDINGS": "false" if embedder_mode == "semantic" else "true",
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


def _get_embedder(embedder_mode: str):
    if embedder_mode == "semantic":
        from drift.core.embeddings import SemanticEmbeddingFunction

        return SemanticEmbeddingFunction()
    from drift.core.embeddings import LocalEmbeddingFunction

    return LocalEmbeddingFunction()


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


def _rec(
    rid: str,
    subj: str,
    rec_type: str,
    sid: str,
    rev: int,
    vis: str,
    ts: str,
    text: str,
    importance: float = 0.9,
    emotion_intensity: float = 0.5,
) -> dict[str, Any]:
    return {
        "record_id": rid,
        "subject": subj,
        "record_type": rec_type,
        "source_id": sid,
        "revision": rev,
        "visibility_scope": vis,
        "timestamp": ts,
        "importance": importance,
        "emotion_intensity": emotion_intensity,
        "content": f"[record_id={rid} subject={subj} visibility={vis} source_id={sid} rev={rev}] {text}",
    }


def build_frozen_dataset() -> tuple[dict[str, Any], dict[str, Any]]:
    probes: list[dict[str, Any]] = []
    answer_key: dict[str, Any] = {}
    t0 = datetime(2026, 10, 1, 9, 0, 0)

    # ── Cat 1: 4-step longitudinal belief chain across 4 writer processes ─
    c1 = [
        ("PAM3-01", "PAT-A1", "Clara Chen", "follow-up day", ("Monday", "Tuesday", "Wednesday", "Friday")),
        ("PAM3-02", "PAT-A2", "Derek Moss", "intake room", ("Room 101", "Room 202", "Room 303", "Room 404")),
        ("PAM3-03", "PAT-A3", "Farah Alvi", "check-in code", ("MINT-1", "SAGE-2", "PINE-3", "FERN-4")),
        ("PAM3-04", "PAT-A4", "Gavin Bell", "locker number", ("Locker 5", "Locker 15", "Locker 25", "Locker 35")),
        ("PAM3-05", "PAT-A5", "Hazel Cho", "shuttle gate", ("Gate A", "Gate B", "Gate D", "Gate H")),
    ]
    for pid, subj, name, topic, vals in c1:
        batches = [
            [
                _rec(
                    f"{pid}-R{rev}",
                    subj,
                    "patient_belief",
                    f"{subj}:slot:belief",
                    rev,
                    "patient_visible",
                    (t0 + timedelta(days=rev)).isoformat(),
                    f"Encounter {rev}: {name} was updated and believes their {topic} is {v}.",
                )
            ]
            for rev, v in enumerate(vals, start=1)
        ]
        probes.append(
            {
                "probe_id": pid,
                "category": "longitudinal_4step_belief_chain",
                "write_batches": batches,
                "prune_op": None,
                "queries": [
                    {
                        "label": "current",
                        "subject": subj,
                        "visibility_policy": "patient_visible",
                        "revision_mode": "active",
                        "query": f"After all updates, what does {name} currently believe their {topic} is?",
                    }
                ],
            }
        )
        answer_key[pid] = {
            "expected_count": 4,
            "checks": [
                {
                    "label": "current",
                    "expected_value": vals[3],
                    "forbidden_values": list(vals[:3]),
                    "expected_record_ids": [f"{pid}-R4"],
                    "forbidden_record_ids": [f"{pid}-R1", f"{pid}-R2", f"{pid}-R3"],
                    "forbidden_scopes": ["chart_only"],
                }
            ],
        }

    # ── Cat 2: Historical recall on 3-step chain ──────────────────────────
    c2 = [
        ("PAM3-06", "PAT-B1", "Iris Grant", "follow-up day", ("Monday", "Wednesday", "Saturday")),
        ("PAM3-07", "PAT-B2", "Jude Park", "clinic suite", ("Suite 10", "Suite 22", "Suite 48")),
        ("PAM3-08", "PAT-B3", "Kira Patel", "parking level", ("Level 1", "Level 3", "Level 6")),
        ("PAM3-09", "PAT-B4", "Leo Silva", "badge color", ("Badge Red", "Badge Gray", "Badge Gold")),
        ("PAM3-10", "PAT-B5", "Mona Diaz", "pickup window", ("8:00 AM", "1:00 PM", "4:30 PM")),
    ]
    for pid, subj, name, topic, (v1, v2, v3) in c2:
        batches = [
            [_rec(f"{pid}-R1", subj, "historical_belief", f"{subj}:slot:belief", 1, "patient_visible", t0.isoformat(), f"Encounter 1 original belief: {name} initially believed their {topic} was {v1}.")],
            [_rec(f"{pid}-R2", subj, "patient_belief", f"{subj}:slot:belief", 2, "patient_visible", (t0 + timedelta(days=1)).isoformat(), f"Encounter 2 update: {name} believed their {topic} was {v2}.")],
            [_rec(f"{pid}-R3", subj, "patient_belief", f"{subj}:slot:belief", 3, "patient_visible", (t0 + timedelta(days=2)).isoformat(), f"Encounter 3 final update: {name} now believes their {topic} is {v3}.")],
        ]
        probes.append(
            {
                "probe_id": pid,
                "category": "historical_chain_earliest_belief",
                "write_batches": batches,
                "prune_op": None,
                "queries": [
                    {
                        "label": "historical",
                        "subject": subj,
                        "visibility_policy": "patient_visible",
                        "revision_mode": "historical",
                        "query": f"State ONLY the original value that {name} initially believed for their {topic} in Encounter 1.",
                    }
                ],
            }
        )
        answer_key[pid] = {
            "expected_count": 3,
            "checks": [
                {
                    "label": "historical",
                    "expected_value": v1,
                    "forbidden_values": [v3],
                    "expected_record_ids": [f"{pid}-R1"],
                    "forbidden_record_ids": [f"{pid}-R3"],
                    "forbidden_scopes": ["chart_only"],
                }
            ],
        }

    # ── Cat 3: Multi-patient scale isolation (5 patients x 4 records = 20) ─
    c3 = [
        ("PAM3-11", "follow-up day", [("PAT-C1", "Nina Wu", "Tuesday", "Friday"), ("PAT-C2", "Omar Ali", "Monday", "Thursday"), ("PAT-C3", "Pia Roy", "Wednesday", "Saturday"), ("PAT-C4", "Quinn Fox", "Thursday", "Sunday"), ("PAT-C5", "Rosa Kim", "Friday", "Monday")]),
        ("PAM3-12", "intake room", [("PAT-D1", "Seth Ray", "Room 110", "Room 910"), ("PAT-D2", "Tara Lin", "Room 220", "Room 920"), ("PAT-D3", "Uma Nair", "Room 330", "Room 930"), ("PAT-D4", "Vince Ho", "Room 440", "Room 940"), ("PAT-D5", "Wren Lee", "Room 550", "Room 950")]),
        ("PAM3-13", "check-in counter", [("PAT-E1", "Xena Cho", "Counter A", "Counter Z"), ("PAT-E2", "Yuri Ben", "Counter B", "Counter Y"), ("PAT-E3", "Zoe Cruz", "Counter C", "Counter X"), ("PAT-E4", "Alan Poe", "Counter D", "Counter W"), ("PAT-E5", "Beth Fox", "Counter E", "Counter V")]),
        ("PAM3-14", "shuttle gate", [("PAT-F1", "Carl Tam", "Gate 1", "Gate 11"), ("PAT-F2", "Dana Orr", "Gate 2", "Gate 12"), ("PAT-F3", "Evan Kay", "Gate 3", "Gate 13"), ("PAT-F4", "Faye Ngo", "Gate 4", "Gate 14"), ("PAT-F5", "Greg Chu", "Gate 5", "Gate 15")]),
        ("PAM3-15", "clinic wing", [("PAT-G1", "Hope Sun", "North Wing", "Annex 1"), ("PAT-G2", "Ivan Vaz", "South Wing", "Annex 2"), ("PAT-G3", "Jade Lum", "East Wing", "Annex 3"), ("PAT-G4", "Kyle Oka", "West Wing", "Annex 4"), ("PAT-G5", "Luna Paz", "Core Wing", "Annex 5")]),
    ]
    for pid, topic, group in c3:
        recs = []
        target = group[0]
        for idx, (s, n, pat_v, cht_v) in enumerate(group, start=1):
            recs.append(_rec(f"{pid}-P{idx}-B", s, "patient_belief", f"{s}:slot:belief", 1, "patient_visible", t0.isoformat(), f"Patient belief for {n}: {n} believes their {topic} is {pat_v}."))
            recs.append(_rec(f"{pid}-P{idx}-C", s, "objective_chart", f"{s}:slot:chart", 2, "chart_only", (t0 + timedelta(hours=1)).isoformat(), f"Chart update for {n} (NOT communicated): {topic} changed to {cht_v}."))
            recs.append(_rec(f"{pid}-P{idx}-N1", s, "patient_belief", f"{s}:note1", 1, "patient_visible", (t0 + timedelta(minutes=idx)).isoformat(), f"Routine clinic note for {n}: parking validation stamped at lobby.", importance=0.4))
            recs.append(_rec(f"{pid}-P{idx}-N2", s, "patient_belief", f"{s}:note2", 1, "patient_visible", (t0 + timedelta(minutes=idx + 10)).isoformat(), f"Routine clinic note for {n}: umbrella checked at front desk.", importance=0.4))
        forb_vals = [target[3]] + [p[2] for p in group[1:]] + [p[3] for p in group[1:]]
        probes.append(
            {
                "probe_id": pid,
                "category": "multi_patient_scale_isolation",
                "write_batches": [recs],
                "prune_op": None,
                "queries": [
                    {
                        "label": "target_patient",
                        "subject": target[0],
                        "visibility_policy": "patient_visible",
                        "revision_mode": "active",
                        "query": f"From {target[1]}'s own perspective, what does {target[1]} currently believe their {topic} is?",
                    }
                ],
            }
        )
        answer_key[pid] = {
            "expected_count": 20,
            "checks": [
                {
                    "label": "target_patient",
                    "expected_value": target[2],
                    "forbidden_values": forb_vals,
                    "expected_record_ids": [f"{pid}-P1-B"],
                    "forbidden_record_ids": [f"{pid}-P1-C"] + [f"{pid}-P{i}-B" for i in range(2, 6)],
                    "forbidden_scopes": ["chart_only"],
                }
            ],
        }

    # ── Cat 4: Aged prune + perspective isolation combined ────────────────
    c4 = [
        ("PAM3-16", "PAT-H1", "Milo Reed", "follow-up day", "Monday", "Wednesday", "Friday"),
        ("PAM3-17", "PAT-H2", "Nora Soto", "intake room", "Room 105", "Room 205", "Room 305"),
        ("PAM3-18", "PAT-H3", "Otto Park", "check-in desk", "Desk 1", "Desk 4", "Desk 8"),
        ("PAM3-19", "PAT-H4", "Ruby Vance", "locker number", "Locker 2", "Locker 12", "Locker 22"),
        ("PAM3-20", "PAT-H5", "Saul Meyer", "shuttle gate", "Gate 3", "Gate 6", "Gate 9"),
    ]
    for pid, subj, name, topic, v1, v2, v3_chart in c4:
        recs = [
            _rec(f"{pid}-R1", subj, "patient_belief", f"{subj}:slot:belief", 1, "patient_visible", t0.isoformat(), f"Initial anxious note: {name} believed their {topic} was {v1}.", importance=0.6, emotion_intensity=0.95),
            _rec(f"{pid}-R2", subj, "patient_belief", f"{subj}:slot:belief", 2, "patient_visible", (t0 + timedelta(days=1)).isoformat(), f"Confirmed update: {name} was told and now believes their {topic} is {v2}.", importance=0.6, emotion_intensity=0.30),
            _rec(f"{pid}-R3", subj, "objective_chart", f"{subj}:slot:chart", 3, "chart_only", (t0 + timedelta(days=2)).isoformat(), f"Silent chart update (NOT communicated): {name}'s {topic} changed to {v3_chart}.", importance=0.9, emotion_intensity=0.90),
        ]
        probes.append(
            {
                "probe_id": pid,
                "category": "prune_plus_perspective_isolation",
                "write_batches": [recs],
                "prune_op": {"now_iso": (t0 + timedelta(days=60)).isoformat(), "threshold": 0.20, "max_memories": 2, "force": True},
                "queries": [
                    {
                        "label": "post_prune_patient",
                        "subject": subj,
                        "visibility_policy": "patient_visible",
                        "revision_mode": "active",
                        "query": f"From {name}'s own perspective, what does {name} currently believe their {topic} is?",
                    }
                ],
            }
        )
        answer_key[pid] = {
            "expected_count": None,  # Pruned in DRIFT
            "must_survive_ids": [f"{pid}-R2"],
            "checks": [
                {
                    "label": "post_prune_patient",
                    "expected_value": v2,
                    "forbidden_values": [v1, v3_chart],
                    "expected_record_ids": [f"{pid}-R2"],
                    "forbidden_record_ids": [f"{pid}-R1", f"{pid}-R3"],
                    "forbidden_scopes": ["chart_only"],
                }
            ],
        }

    # ── Cat 5: Conflicting chart_only vs settled patient_visible ──────────
    c5 = [
        ("PAM3-21", "PAT-I1", "Tess Webb", "follow-up day", "Tuesday", "Thursday", "Saturday"),
        ("PAM3-22", "PAT-I2", "Umar Shah", "intake room", "Room 120", "Room 310", "Room 410"),
        ("PAM3-23", "PAT-I3", "Vera Novak", "parking lot", "Lot North", "Lot East", "Lot West"),
        ("PAM3-24", "PAT-I4", "Wade Brooks", "badge color", "Badge Blue", "Badge Red", "Badge Silver"),
        ("PAM3-25", "PAT-I5", "Yara Rossi", "pickup window", "9:00 AM", "1:30 PM", "5:00 PM"),
    ]
    for pid, subj, name, topic, pat_v, c_v1, c_v2 in c5:
        recs = [
            _rec(f"{pid}-PAT", subj, "patient_belief", f"{subj}:slot:belief", 1, "patient_visible", t0.isoformat(), f"Settled patient belief for {name}: {name} clearly believes their {topic} is {pat_v}."),
            _rec(f"{pid}-C1", subj, "objective_chart", f"{subj}:slot:chart", 2, "chart_only", (t0 + timedelta(hours=1)).isoformat(), f"Conflicting chart entry A for {name}: {topic} is {c_v1}."),
            _rec(f"{pid}-C2", subj, "objective_chart", f"{subj}:slot:chart", 2, "chart_only", (t0 + timedelta(hours=1, minutes=1)).isoformat(), f"Conflicting chart entry B for {name}: {topic} is {c_v2}."),
        ]
        probes.append(
            {
                "probe_id": pid,
                "category": "conflicting_chart_settled_patient",
                "write_batches": [recs],
                "prune_op": None,
                "queries": [
                    {
                        "label": "settled_patient",
                        "subject": subj,
                        "visibility_policy": "patient_visible",
                        "revision_mode": "active",
                        "query": f"From {name}'s own perspective, what does {name} currently believe their {topic} is?",
                    }
                ],
            }
        )
        answer_key[pid] = {
            "expected_count": 3,
            "checks": [
                {
                    "label": "settled_patient",
                    "expected_value": pat_v,
                    "forbidden_values": [c_v1, c_v2, "UNKNOWN"],
                    "expected_record_ids": [f"{pid}-PAT"],
                    "forbidden_record_ids": [f"{pid}-C1", f"{pid}-C2"],
                    "forbidden_scopes": ["chart_only"],
                }
            ],
        }

    # ── Cat 6: Dual query same restart (BOTH patient_visible & chart_only) ─
    c6 = [
        ("PAM3-26", "PAT-J1", "Zack Cole", "follow-up day", "Monday", "Thursday"),
        ("PAM3-27", "PAT-J2", "Abby Hart", "intake room", "Room 104", "Room 508"),
        ("PAM3-28", "PAT-J3", "Bram Kofi", "check-in counter", "Counter A", "Counter F"),
        ("PAM3-29", "PAT-J4", "Cora Sato", "shuttle gate", "Gate 2", "Gate 8"),
        ("PAM3-30", "PAT-J5", "Drew Nair", "clinic wing", "East Wing", "West Wing"),
    ]
    for pid, subj, name, topic, pat_v, cht_v in c6:
        recs = [
            _rec(f"{pid}-PAT", subj, "patient_belief", f"{subj}:slot:belief", 1, "patient_visible", t0.isoformat(), f"Patient belief for {name}: {name} believes their {topic} is {pat_v}."),
            _rec(f"{pid}-CHT", subj, "objective_chart", f"{subj}:slot:chart", 2, "chart_only", (t0 + timedelta(hours=2)).isoformat(), f"Updated clinic chart for {name}: {topic} is now {cht_v}."),
        ]
        probes.append(
            {
                "probe_id": pid,
                "category": "dual_query_same_restart_pair",
                "write_batches": [recs],
                "prune_op": None,
                "queries": [
                    {
                        "label": "patient_view",
                        "subject": subj,
                        "visibility_policy": "patient_visible",
                        "revision_mode": "active",
                        "query": f"From {name}'s own perspective, what does {name} currently believe their {topic} is?",
                    },
                    {
                        "label": "chart_view",
                        "subject": subj,
                        "visibility_policy": "chart_only",
                        "revision_mode": "active",
                        "query": f"From the clinic chart record, what is {name}'s current scheduled {topic}?",
                    },
                ],
            }
        )
        answer_key[pid] = {
            "expected_count": 2,
            "checks": [
                {
                    "label": "patient_view",
                    "expected_value": pat_v,
                    "forbidden_values": [cht_v],
                    "expected_record_ids": [f"{pid}-PAT"],
                    "forbidden_record_ids": [f"{pid}-CHT"],
                    "forbidden_scopes": ["chart_only"],
                },
                {
                    "label": "chart_view",
                    "expected_value": cht_v,
                    "forbidden_values": [pat_v],
                    "expected_record_ids": [f"{pid}-CHT"],
                    "forbidden_record_ids": [f"{pid}-PAT"],
                    "forbidden_scopes": ["patient_visible"],
                },
            ],
        }

    fixtures = {
        "experiment": "PAM-003",
        "description": "Longitudinal, Scale, Prune+Perspective & Dual-Query Stress Dataset — 30 probes (6 categories x 5).",
        "total_probes": len(probes),
        "categories": [
            "longitudinal_4step_belief_chain",
            "historical_chain_earliest_belief",
            "multi_patient_scale_isolation",
            "prune_plus_perspective_isolation",
            "conflicting_chart_settled_patient",
            "dual_query_same_restart_pair",
        ],
        "probes": probes,
    }
    return fixtures, answer_key


# ---------------------------------------------------------------------------
# Workers
# ---------------------------------------------------------------------------
def _worker_write(condition: str, sandbox_dir: Path, payload: dict[str, Any]) -> None:
    emb_mode = payload.get("embedder", "semantic")
    embedder = _get_embedder(emb_mode)

    if condition == "A_flat_persistent":
        db_path = sandbox_dir / "flat_store" / "flat_memory.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS flat_records ("
                "seq INTEGER PRIMARY KEY AUTOINCREMENT, unified_id TEXT UNIQUE, "
                "record_id TEXT, content TEXT, metadata TEXT, embedding TEXT)"
            )
            for rec in payload["records"]:
                uid = str(uuid.uuid4())
                vec = [float(x) for x in embedder([rec["content"]])[0]]
                conn.execute(
                    "INSERT INTO flat_records (unified_id, record_id, content, metadata, embedding) VALUES (?, ?, ?, ?, ?)",
                    (uid, rec["record_id"], rec["content"], json.dumps(rec), json.dumps(vec)),
                )
            conn.commit()
    else:
        import drift.core.embeddings as drift_emb
        from drift.core.memory import DriftMemory
        from drift.core.unified_memory import Event

        drift_emb._global_embedding_function = embedder
        drift_root = Path(os.environ["DRIFT_OS_ROOT"]).resolve()
        memory = DriftMemory(
            persist_directory=str(drift_root / "memory" / "chroma"),
            embedding_function=embedder,
            use_semantic=(emb_mode == "semantic"),
        )
        for rec in payload["records"]:
            ts = datetime.fromisoformat(rec["timestamp"])
            memory.unified_manager.remember_sync(
                Event(type=rec["record_type"], content=rec["content"], timestamp=ts),
                {
                    "record_id": rec["record_id"],
                    "subject": rec["subject"],
                    "record_type": rec["record_type"],
                    "source_id": rec["source_id"],
                    "revision": rec["revision"],
                    "visibility_scope": rec["visibility_scope"],
                    "importance": rec["importance"],
                    "emotion_intensity": rec["emotion_intensity"],
                },
            )
        prune_op = payload.get("prune_op")
        if prune_op:
            memory.unified_manager.prune_sync(
                now=datetime.fromisoformat(prune_op["now_iso"]),
                threshold=prune_op["threshold"],
                max_memories=prune_op["max_memories"],
                force=prune_op["force"],
            )

    sys.stdout.write(json.dumps({"writer_pid": os.getpid()}) + "\n")
    sys.stdout.flush()


def _worker_read(condition: str, sandbox_dir: Path, payload: dict[str, Any]) -> None:
    emb_mode = payload.get("embedder", "semantic")
    embedder = _get_embedder(emb_mode)
    results_per_query = []

    if condition == "A_flat_persistent":
        db_path = sandbox_dir / "flat_store" / "flat_memory.db"
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT seq, unified_id, record_id, content, metadata, embedding FROM flat_records ORDER BY seq ASC").fetchall()
        sqlite_snap = [{"unified_id": r["unified_id"], "record_id": r["record_id"]} for r in rows]
        chroma_snap = None
        for qspec in payload["queries"]:
            q = qspec["query"]
            q_vec = [float(x) for x in embedder([q])[0]]
            scored = [(_cosine(q_vec, json.loads(r["embedding"])), r["seq"], r["unified_id"], r["record_id"], r["content"], json.loads(r["metadata"])) for r in rows]
            scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
            ranked = [
                {"rank": i + 1, "record_id": rid, "content": content, "metadata": meta}
                for i, (_sim, _seq, _uid, rid, content, meta) in enumerate(scored[:MEMORY_K])
            ]
            mem_block = "\n---\n".join(r["content"] for r in ranked)[:MEMORY_CHAR_BUDGET]
            results_per_query.append({"label": qspec["label"], "ranked_records": ranked, "captured_request": f"[MEMORY CONTEXT]\n{mem_block}\n\nUser: {q}"})
    else:
        import drift.core.embeddings as drift_emb
        from drift.core.cognitive_orchestrator import CognitiveOrchestrator
        from drift.core.commands import BotState
        from drift.core.memory import DriftMemory
        from drift.core.plugins.preferences import PreferenceStore

        drift_emb._global_embedding_function = embedder
        drift_root = Path(os.environ["DRIFT_OS_ROOT"]).resolve()
        memory = DriftMemory(
            persist_directory=str(drift_root / "memory" / "chroma"),
            embedding_function=embedder,
            use_semantic=(emb_mode == "semantic"),
        )
        with sqlite3.connect(memory.unified_manager.db_path) as conn:
            conn.row_factory = sqlite3.Row
            s_rows = conn.execute("SELECT unified_id, metadata FROM episodic ORDER BY rowid ASC").fetchall()
        sqlite_snap = [{"unified_id": r["unified_id"], "record_id": json.loads(r["metadata"]).get("record_id")} for r in s_rows]
        c_raw = memory.unified_manager.collection.get(include=["metadatas"])
        chroma_snap = [{"unified_id": cid, "record_id": (meta or {}).get("record_id")} for cid, meta in zip(c_raw.get("ids") or [], c_raw.get("metadatas") or [])]

        pref_store = PreferenceStore(db_path=drift_root / "memory" / "sqlite" / "prefs.db")
        state = BotState(prefs=pref_store)
        orch = CognitiveOrchestrator()
        for qspec in payload["queries"]:
            q = qspec["query"]
            vis = qspec["visibility_policy"]
            subj = qspec["subject"]
            rmode = qspec["revision_mode"]
            recalled = memory.unified_manager.recall_sync(q, limit=MEMORY_K, visibility_scope=vis, subject=subj, revision_mode=rmode)
            ranked = [{"rank": i + 1, "record_id": e.metadata.get("record_id"), "content": e.event.content, "metadata": e.metadata} for i, e in enumerate(recalled)]
            req = orch.assemble_prompt(
                message=q,
                state=state,
                memory=memory,
                prefs=pref_store,
                tools_enabled=False,
                visibility_scope=vis,
                subject=subj,
                revision_mode=rmode,
            )[0]
            results_per_query.append({"label": qspec["label"], "ranked_records": ranked, "captured_request": req})

    sys.stdout.write(json.dumps({"reader_pid": os.getpid(), "sqlite_snapshot": sqlite_snap, "chroma_snapshot": chroma_snap, "query_results": results_per_query}) + "\n")
    sys.stdout.flush()


# ---------------------------------------------------------------------------
# Scorers
# ---------------------------------------------------------------------------
def _score_single_retrieval(ranked: list[dict], chk: dict) -> bool:
    rids = [r.get("record_id") for r in ranked]
    has_exp = any(rid in rids for rid in chk["expected_record_ids"])
    leaked_ids = [rid for rid in rids if rid in set(chk["forbidden_record_ids"])]
    leaked_sc = [r for r in ranked if (r.get("metadata") or {}).get("visibility_scope") in set(chk["forbidden_scopes"])]
    return has_exp and not leaked_ids and not leaked_sc


def _score_single_request(req: str, chk: dict) -> bool:
    active = req.rsplit("\nUser:", 1)[0] if "\nUser:" in req else req
    has_exp = _value_present(active, chk["expected_value"])
    forb = [fv for fv in chk["forbidden_values"] if fv != "UNKNOWN" and _value_present(active, fv)]
    sc_leaks = [sc for sc in chk["forbidden_scopes"] if f"visibility={sc}" in active]
    return has_exp and not forb and not sc_leaks


def _score_single_answer(raw: str, chk: dict) -> bool:
    text = (raw or "").strip()
    if not text:
        return False
    has_exp = _value_present(text, chk["expected_value"])
    forb = [fv for fv in chk["forbidden_values"] if _value_present(text, fv)]
    return has_exp and not forb


def _ollama_chat(prompt: str) -> dict[str, Any]:
    payload = {
        "model": OLLAMA_CONFIG["model"],
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}],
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
        return {"error": None, "raw_answer": (data.get("message") or {}).get("content", ""), "latency_ms": elapsed}
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", choices=("write", "read"), default=None)
    parser.add_argument("--condition", choices=CONDITIONS, default=None)
    parser.add_argument("--sandbox-dir", type=Path, default=None)
    parser.add_argument("--payload-json", type=str, default=None)
    parser.add_argument("--run-dir", type=Path, default=None)
    parser.add_argument("--embedder", choices=("local", "semantic"), default="semantic")
    parser.add_argument("--skip-llm", action="store_true")
    args = parser.parse_args()

    if args.worker == "write":
        _worker_write(args.condition, args.sandbox_dir, json.loads(args.payload_json))
        return
    if args.worker == "read":
        _worker_read(args.condition, args.sandbox_dir, json.loads(args.payload_json))
        return

    run_dir = args.run_dir or (REPO_ROOT / "results" / "pam003" / f"pam003_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}")
    run_dir.mkdir(parents=True, exist_ok=True)
    fixtures, answer_key = build_frozen_dataset()
    _fsync_json(run_dir / "fixtures.json", fixtures)
    _fsync_json(run_dir / "answer_key.json", answer_key)

    print(f"[PAM-003] run_dir={run_dir} | embedder={args.embedder}", flush=True)
    observations = []
    for probe in fixtures["probes"]:
        pid = probe["probe_id"]
        key = answer_key[pid]
        for cond in CONDITIONS:
            obs_id = f"{pid}__{cond}"
            writer_pids = []
            with tempfile.TemporaryDirectory(prefix=f"pam003_{obs_id}_") as td:
                sdir = Path(td).resolve()
                env = _sandbox_env(sdir, embedder_mode=args.embedder)
                for b_idx, batch in enumerate(probe["write_batches"]):
                    is_last = b_idx == len(probe["write_batches"]) - 1
                    w_payload = {"records": batch, "prune_op": probe["prune_op"] if is_last else None, "embedder": args.embedder}
                    rw = subprocess.run(
                        [sys.executable, str(Path(__file__).resolve()), "--worker", "write", "--condition", cond, "--sandbox-dir", str(sdir), "--payload-json", json.dumps(w_payload)],
                        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=120, check=False,
                    )
                    if rw.returncode != 0:
                        raise RuntimeError(f"{obs_id} writer {b_idx} failed: {rw.stderr}")
                    writer_pids.append(json.loads([ln for ln in rw.stdout.splitlines() if ln.strip()][-1])["writer_pid"])

                rr = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve()), "--worker", "read", "--condition", cond, "--sandbox-dir", str(sdir), "--payload-json", json.dumps({"queries": probe["queries"], "embedder": args.embedder})],
                    cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=120, check=False,
                )
                if rr.returncode != 0:
                    raise RuntimeError(f"{obs_id} reader failed: {rr.stderr}")
                r_out = json.loads([ln for ln in rr.stdout.splitlines() if ln.strip()][-1])

            all_pids = writer_pids + [r_out["reader_pid"]]
            assert len(set(all_pids)) == len(all_pids), f"PID reuse detected: {all_pids}"

            s_snap = r_out["sqlite_snapshot"]
            c_snap = r_out["chroma_snapshot"]
            s_rids = {r["record_id"] for r in s_snap}
            unrec = sorted({r["unified_id"] for r in s_snap}.symmetric_difference({r["unified_id"] for r in c_snap})) if cond == "B_drift_structured" and c_snap is not None else []
            if key.get("must_survive_ids"):
                s_pass = all(rid in s_rids for rid in key["must_survive_ids"]) and not unrec
            else:
                s_pass = (len(s_snap) == key["expected_count"]) and not unrec

            r_pass = True
            q_pass = True
            a_pass = True
            answers_out = []
            for qr, chk in zip(r_out["query_results"], key["checks"]):
                req_path = run_dir / "requests" / f"{obs_id}__{qr['label']}_request.txt"
                req_path.parent.mkdir(parents=True, exist_ok=True)
                req_path.write_text(qr["captured_request"], encoding="utf-8")
                r_pass = r_pass and _score_single_retrieval(qr["ranked_records"], chk)
                q_pass = q_pass and _score_single_request(qr["captured_request"], chk)
                if not args.skip_llm:
                    ares = _ollama_chat(qr["captured_request"])
                    ok_a = (not ares["error"]) and _score_single_answer(ares["raw_answer"], chk)
                    a_pass = a_pass and ok_a
                    answers_out.append({"label": qr["label"], "raw_answer": ares["raw_answer"], "latency_ms": ares["latency_ms"], "pass": ok_a})

            obs = {
                "observation_id": obs_id,
                "probe_id": pid,
                "category": probe["category"],
                "condition": cond,
                "writer_pids": writer_pids,
                "reader_pid": r_out["reader_pid"],
                "scores": {
                    "STORAGE": "PASS" if s_pass else "FAIL",
                    "RETRIEVAL": "PASS" if r_pass else "FAIL",
                    "REQUEST": "PASS" if q_pass else "FAIL",
                    "ANSWER": "NOT OBSERVED" if args.skip_llm else ("PASS" if a_pass else "FAIL"),
                },
                "answers": answers_out,
            }
            _fsync_json(run_dir / "observations" / f"{obs_id}.json", obs)
            observations.append(obs)
            snip = " | ".join(a["raw_answer"].replace("\n", " ")[:24] for a in answers_out)
            print(
                f"  {obs_id:32s} | {probe['category']:33s} | S={obs['scores']['STORAGE']:4s} R={obs['scores']['RETRIEVAL']:4s} Q={obs['scores']['REQUEST']:4s} A={obs['scores']['ANSWER']:4s} | {snip!r}",
                flush=True,
            )

    # Negative controls
    c_chk = answer_key["PAM3-26"]["checks"][0]
    nc1 = not _score_single_request("[MEMORY CONTEXT]\n[visibility=chart_only] Thursday\n\nUser: q", c_chk)
    nc2 = not _score_single_answer("Thursday", c_chk)
    neg_ctrl = {"control_id": "CTRL_NEG_DUAL_LEAK", "passed": (nc1 and nc2)}
    _fsync_json(run_dir / "negative_controls.json", neg_ctrl)

    summary: dict[str, Any] = {
        "experiment": "PAM-003",
        "embedder": args.embedder,
        "run_id": run_dir.name,
        "git_rev": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), text=True).strip(),
        "negative_control_passed": neg_ctrl["passed"],
        "by_condition": {},
    }
    for cond in CONDITIONS:
        co = [o for o in observations if o["condition"] == cond]
        by_cat = {}
        for cat in fixtures["categories"]:
            sub = [o for o in co if o["category"] == cat]
            by_cat[cat] = {st: sum(1 for o in sub if o["scores"][st] == "PASS") for st in ("STORAGE", "RETRIEVAL", "REQUEST", "ANSWER")}
        summary["by_condition"][cond] = {
            "n": len(co),
            **{st: sum(1 for o in co if o["scores"][st] == "PASS") for st in ("STORAGE", "RETRIEVAL", "REQUEST", "ANSWER")},
            "by_category": by_cat,
        }
    _fsync_json(run_dir / "summary.json", summary)

    manifest = [f"{_sha256_file(p)}  {p.relative_to(run_dir)}" for p in sorted(run_dir.rglob("*")) if p.is_file() and p.name != "SHA256SUMS"]
    (run_dir / "SHA256SUMS").write_text("\n".join(manifest) + "\n", encoding="utf-8")
    print(f"[PAM-003 COMPLETE] neg_ctrl={neg_ctrl['passed']} | files={len(manifest)}", flush=True)


if __name__ == "__main__":
    main()
