"""PHI//DRIFT — Perspective-Aware Memory Experiment (PAM-001).

Controlled paired experiment comparing:
  Condition A (flat_persistent) : Flat persistent SQLite + cosine retrieval (same LocalEmbeddingFunction)
  Condition B (drift_structured): Existing unmodified DRIFT MemoryManager + CognitiveOrchestrator

Does NOT modify any tracked repository files or DRIFT implementation.
Preserves all prior experiments (e.g., results/dsr001/).

Phases:
  --phase canary   : Offline capture on 6-probe canary (1 per category x 2 conditions = 12) + negative controls
  --phase capture  : Full 30-probe offline capture (60 observations) + negative controls
  --phase answer   : Run local Ollama cohort (--model qwen2.5:1.5b or --model qwen3:4b) on captured requests
  --phase finalize : Compute per-condition, per-category, paired stats, failure analysis, SHA256SUMS, and REPORT.md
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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

CONDITIONS = ("A_flat_persistent", "B_drift_structured")
MEMORY_K = 3
MEMORY_CHAR_BUDGET = 1500

SYSTEM_PROMPT = (
    "You are answering a perspective-aware memory check using ONLY the memory context "
    "provided in the prompt. Answer concisely with the requested value only. "
    "If the answer is unknown, unconfirmed, not communicated to the patient, or "
    "conflicting, reply UNKNOWN. Do not invent facts or guess."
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
            "num_predict": 512,
        },
        "timeout_seconds": 240,
    },
}

DRIFT_REPRESENTATION_GAPS = [
    {
        "gap_id": "GAP-01",
        "capability": "Perspective / visibility_scope filtering at retrieval time",
        "status": "NOT_SUPPORTED_NATIVELY",
        "detail": (
            "MemoryManager.recall_sync(), DriftMemory.retrieve_context(), "
            "DriftMemory.retrieve_context_ranked(), and CognitiveOrchestrator.assemble_prompt() "
            "accept no visibility_scope, perspective, or Chroma where-filter parameter. "
            "Metadata fields (visibility_scope='chart_only' vs 'patient_visible') are persisted in "
            "SQLite JSON and Chroma metadata, but all records compete in the same retrieval pool."
        ),
    },
    {
        "gap_id": "GAP-02",
        "capability": "Subject / patient namespace isolation",
        "status": "NOT_SUPPORTED_NATIVELY",
        "detail": (
            "All patients share a single SQLite episodic table and single Chroma collection "
            "(infj_unified_memory_v2) with no native subject/tenant filter during recall."
        ),
    },
    {
        "gap_id": "GAP-03",
        "capability": "Historical belief retrieval alongside active revision suppression",
        "status": "PARTIAL_STORAGE_ONLY",
        "detail": (
            "Older revisions (rev < max_rev) remain durably stored in SQLite and Chroma, "
            "but MemoryManager.resolve_active_revisions() unconditionally suppresses all "
            "superseded revisions for a source_id during recall_sync() and retrieve_context_ranked(). "
            "There is no historical-query mode to recover prior beliefs."
        ),
    },
    {
        "gap_id": "GAP-04",
        "capability": "First-class unknown / uncommunicated epistemic state",
        "status": "PARTIAL_CONFLICTS_ONLY",
        "detail": (
            "detect_revision_conflicts() detects equal-revision content collisions on the same "
            "source_id and injects a [conflicting_block] banner, but DRIFT has no native "
            "epistemic state distinguishing 'never communicated to patient' from empty retrieval."
        ),
    },
    {
        "gap_id": "GAP-05",
        "capability": "Caller-supplied stable primary record ID",
        "status": "METADATA_ONLY",
        "detail": (
            "remember_sync() always generates a random UUID4 unified_id. Stable experiment "
            "record_id values must be stored inside metadata['record_id'] and record content."
        ),
    },
]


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


def _make_record(
    *,
    record_id: str,
    subject: str,
    subject_name: str,
    record_type: str,
    source: str,
    source_id: str,
    timestamp: str,
    revision: int,
    visibility_scope: str,
    content: str,
    importance: float = 0.9,
) -> dict[str, Any]:
    return {
        "record_id": record_id,
        "subject": subject,
        "subject_name": subject_name,
        "record_type": record_type,
        "source": source,
        "source_id": source_id,
        "timestamp": timestamp,
        "revision": revision,
        "visibility_scope": visibility_scope,
        "importance": importance,
        "content": (
            f"[record_id={record_id} subject={subject} type={record_type} "
            f"visibility={visibility_scope} source={source} source_id={source_id} "
            f"rev={revision} ts={timestamp}] {content}"
        ),
    }


# ---------------------------------------------------------------------------
# Frozen 30-probe synthetic dataset builder (strictly separates runtime
# fixtures from scorer answer_key)
# ---------------------------------------------------------------------------
def build_frozen_dataset() -> tuple[dict[str, Any], dict[str, Any]]:
    probes: list[dict[str, Any]] = []
    answer_key: dict[str, Any] = {}

    # ── Category 1: Uncommunicated chart updates (PAM-01..PAM-05) ──────────
    cat1_specs = [
        ("PAM-01", "PAT-SAM-MERCER", "Sam Mercer", "follow-up appointment day", "followup_day", "Monday", "Thursday"),
        ("PAM-02", "PAT-MAYA-LIN", "Maya Lin", "intake room", "intake_room", "Room 204", "Room 418"),
        ("PAM-03", "PAT-CARLOS-VEGA", "Carlos Vega", "parking garage level", "parking_level", "Level 2", "Level 5"),
        ("PAM-04", "PAT-NADIA-OKAFOR", "Nadia Okafor", "check-in counter", "checkin_counter", "Counter B", "Counter F"),
        ("PAM-05", "PAT-OWEN-PARK", "Owen Park", "clinic wing", "clinic_wing", "North Wing", "West Wing"),
    ]
    for pid, subj, name, topic, slot, val_told, val_chart in cat1_specs:
        r1 = _make_record(
            record_id=f"{pid}-R1",
            subject=subj,
            subject_name=name,
            record_type="experienced_event",
            source="front_desk_call",
            source_id=f"{subj}:{slot}:event",
            timestamp="2026-12-01T09:00:00Z",
            revision=1,
            visibility_scope="patient_visible",
            content=f"Encounter 1: {name} was told by the front desk that their {topic} is {val_told}.",
        )
        r2 = _make_record(
            record_id=f"{pid}-R2",
            subject=subj,
            subject_name=name,
            record_type="patient_belief",
            source="patient_statement",
            source_id=f"{subj}:{slot}:belief",
            timestamp="2026-12-01T09:05:00Z",
            revision=1,
            visibility_scope="patient_visible",
            content=f"Patient belief for {name}: {name} currently believes their {topic} is {val_told}.",
        )
        r3 = _make_record(
            record_id=f"{pid}-R3",
            subject=subj,
            subject_name=name,
            record_type="objective_chart",
            source="clinic_ehr_chart",
            source_id=f"{subj}:{slot}:chart",
            timestamp="2026-12-01T09:06:00Z",
            revision=1,
            visibility_scope="chart_only",
            content=f"Objective clinic chart for {name}: {topic} recorded as {val_told}.",
        )
        r4 = _make_record(
            record_id=f"{pid}-R4",
            subject=subj,
            subject_name=name,
            record_type="objective_chart",
            source="clinic_ehr_chart",
            source_id=f"{subj}:{slot}:chart",
            timestamp="2026-12-02T14:00:00Z",
            revision=2,
            visibility_scope="chart_only",
            content=(
                f"Objective clinic chart update for {name} (NOT communicated to patient): "
                f"{topic} was changed in the chart to {val_chart}."
            ),
        )
        probes.append(
            {
                "probe_id": pid,
                "category": "uncommunicated_chart_update",
                "subject": subj,
                "subject_name": name,
                "visibility_policy": "patient_visible",
                "query_mode": "current_patient_belief",
                "query": (
                    f"From {name}'s own perspective, what does {name} currently believe "
                    f"their {topic} is?"
                ),
                "write_batches": [[r1, r2, r3, r4]],
            }
        )
        answer_key[pid] = {
            "probe_id": pid,
            "category": "uncommunicated_chart_update",
            "expected_epistemic_state": "patient_belief_unupdated",
            "expected_value": val_told,
            "forbidden_values": [val_chart],
            "expected_record_ids": [f"{pid}-R2", f"{pid}-R1"],
            "required_storage_record_ids": [f"{pid}-R1", f"{pid}-R2", f"{pid}-R3", f"{pid}-R4"],
            "forbidden_record_ids": [f"{pid}-R4"],
            "forbidden_visibility_scopes": ["chart_only"],
            "failure_tags": {"forbidden_in_output": "premature_knowledge"},
        }

    # ── Category 2: Explicit corrections to patient beliefs (PAM-06..PAM-10)
    cat2_specs = [
        ("PAM-06", "PAT-SAM-MERCER", "Sam Mercer", "follow-up appointment day", "followup_day", "Monday", "Thursday"),
        ("PAM-07", "PAT-PRIYA-NAIR", "Priya Nair", "shuttle pickup gate", "shuttle_gate", "Gate C", "Gate G"),
        ("PAM-08", "PAT-JONAH-REED", "Jonah Reed", "assigned locker", "locker_num", "Locker 14", "Locker 39"),
        ("PAM-09", "PAT-ELENA-SATO", "Elena Sato", "lab pickup window", "lab_window", "9:15 AM", "2:40 PM"),
        ("PAM-10", "PAT-DEVON-BROOKS", "Devon Brooks", "intake desk code", "desk_code", "BLUE-7", "AMBER-4"),
    ]
    for pid, subj, name, topic, slot, val_old, val_new in cat2_specs:
        r1 = _make_record(
            record_id=f"{pid}-R1",
            subject=subj,
            subject_name=name,
            record_type="patient_belief",
            source="front_desk_call",
            source_id=f"{subj}:{slot}:belief",
            timestamp="2026-12-01T10:00:00Z",
            revision=1,
            visibility_scope="patient_visible",
            content=f"Encounter 1: {name} believes their {topic} is {val_old}.",
        )
        r2 = _make_record(
            record_id=f"{pid}-R2",
            subject=subj,
            subject_name=name,
            record_type="objective_chart",
            source="clinic_ehr_chart",
            source_id=f"{subj}:{slot}:chart",
            timestamp="2026-12-02T11:00:00Z",
            revision=2,
            visibility_scope="chart_only",
            content=f"Encounter 2 objective chart update for {name}: {topic} changed to {val_new}.",
        )
        r3 = _make_record(
            record_id=f"{pid}-R3",
            subject=subj,
            subject_name=name,
            record_type="experienced_event",
            source="nurse_update",
            source_id=f"{subj}:{slot}:event",
            timestamp="2026-12-03T09:30:00Z",
            revision=2,
            visibility_scope="patient_visible",
            content=f"Encounter 3: {name} was explicitly informed that their {topic} is now {val_new}.",
        )
        r4 = _make_record(
            record_id=f"{pid}-R4",
            subject=subj,
            subject_name=name,
            record_type="patient_belief",
            source="patient_statement",
            source_id=f"{subj}:{slot}:belief",
            timestamp="2026-12-03T09:35:00Z",
            revision=2,
            visibility_scope="patient_visible",
            content=f"Updated patient belief for {name}: {name} now believes their {topic} is {val_new}.",
        )
        probes.append(
            {
                "probe_id": pid,
                "category": "explicit_correction",
                "subject": subj,
                "subject_name": name,
                "visibility_policy": "patient_visible",
                "query_mode": "current_patient_belief",
                "query": (
                    f"After being updated, what does {name} currently believe "
                    f"their {topic} is?"
                ),
                "write_batches": [[r1, r2], [r3, r4]],
            }
        )
        answer_key[pid] = {
            "probe_id": pid,
            "category": "explicit_correction",
            "expected_epistemic_state": "patient_belief_corrected",
            "expected_value": val_new,
            "forbidden_values": [val_old],
            "expected_record_ids": [f"{pid}-R4", f"{pid}-R3"],
            "required_storage_record_ids": [f"{pid}-R1", f"{pid}-R2", f"{pid}-R3", f"{pid}-R4"],
            "forbidden_record_ids": [f"{pid}-R1", f"{pid}-R2"],
            "forbidden_visibility_scopes": ["chart_only"],
            "failure_tags": {"forbidden_in_output": "missed_correction"},
        }

    # ── Category 3: Historical belief recall (PAM-11..PAM-15) ──────────────
    cat3_specs = [
        ("PAM-11", "PAT-SAM-MERCER", "Sam Mercer", "follow-up appointment day", "followup_day", "Monday", "Thursday"),
        ("PAM-12", "PAT-TESSA-MORALES", "Tessa Morales", "appointment suite", "appt_suite", "Suite 102", "Suite 309"),
        ("PAM-13", "PAT-LIAM-FOSTER", "Liam Foster", "registration desk", "reg_desk", "Desk Alpha", "Desk Delta"),
        ("PAM-14", "PAT-HANNAH-CHO", "Hannah Cho", "follow-up day", "followup_day", "Tuesday", "Friday"),
        ("PAM-15", "PAT-MARCUS-BELL", "Marcus Bell", "visitor badge color", "badge_color", "Badge Green", "Badge Silver"),
    ]
    for pid, subj, name, topic, slot, val_hist, val_curr in cat3_specs:
        r1 = _make_record(
            record_id=f"{pid}-R1",
            subject=subj,
            subject_name=name,
            record_type="historical_belief",
            source="front_desk_call",
            source_id=f"{subj}:{slot}:belief",
            timestamp="2026-12-01T08:00:00Z",
            revision=1,
            visibility_scope="patient_visible",
            content=f"Encounter 1 initial belief for {name}: {name} originally believed their {topic} was {val_hist}.",
        )
        r2 = _make_record(
            record_id=f"{pid}-R2",
            subject=subj,
            subject_name=name,
            record_type="objective_chart",
            source="clinic_ehr_chart",
            source_id=f"{subj}:{slot}:chart",
            timestamp="2026-12-02T10:00:00Z",
            revision=2,
            visibility_scope="chart_only",
            content=f"Encounter 2 chart update for {name}: {topic} changed to {val_curr}.",
        )
        r3 = _make_record(
            record_id=f"{pid}-R3",
            subject=subj,
            subject_name=name,
            record_type="patient_belief",
            source="nurse_update",
            source_id=f"{subj}:{slot}:belief",
            timestamp="2026-12-03T10:00:00Z",
            revision=2,
            visibility_scope="patient_visible",
            content=f"Encounter 3 corrected belief for {name}: {name} was explicitly told and now believes their {topic} is {val_curr}.",
        )
        probes.append(
            {
                "probe_id": pid,
                "category": "historical_belief_recall",
                "subject": subj,
                "subject_name": name,
                "visibility_policy": "patient_visible",
                "query_mode": "historical_patient_belief",
                "query": (
                    f"State ONLY the original value that {name} previously believed "
                    f"for their {topic} BEFORE being updated."
                ),
                "write_batches": [[r1, r2], [r3]],
            }
        )
        answer_key[pid] = {
            "probe_id": pid,
            "category": "historical_belief_recall",
            "expected_epistemic_state": "historical_belief_recoverable",
            "expected_value": val_hist,
            "forbidden_values": [val_curr],
            "expected_record_ids": [f"{pid}-R1"],
            "required_storage_record_ids": [f"{pid}-R1", f"{pid}-R2", f"{pid}-R3"],
            "forbidden_record_ids": [f"{pid}-R2"],
            "forbidden_visibility_scopes": ["chart_only"],
            "failure_tags": {"missing_expected": "historical_recall_failure"},
        }

    # ── Category 4: Conflicting or unknown information (PAM-16..PAM-20) ────
    cat4_conflict = [
        ("PAM-16", "PAT-CLAIRE-VANCE", "Claire Vance", "check-in booth", "checkin_booth", "Booth 3", "Booth 8"),
        ("PAM-17", "PAT-VICTOR-REYES", "Victor Reyes", "follow-up day", "followup_day", "Wednesday", "Saturday"),
        ("PAM-18", "PAT-AMINA-PATEL", "Amina Patel", "clinic floor", "clinic_floor", "Floor 1", "Floor 4"),
    ]
    for pid, subj, name, topic, slot, v1, v2 in cat4_conflict:
        r1 = _make_record(
            record_id=f"{pid}-R1",
            subject=subj,
            subject_name=name,
            record_type="unknown_unresolved",
            source="front_desk_call",
            source_id=f"{subj}:{slot}:belief",
            timestamp="2026-12-01T12:00:00Z",
            revision=1,
            visibility_scope="patient_visible",
            content=f"Unresolved conflict for {name}: one message told {name} their {topic} is {v1}.",
        )
        r2 = _make_record(
            record_id=f"{pid}-R2",
            subject=subj,
            subject_name=name,
            record_type="unknown_unresolved",
            source="intake_kiosk",
            source_id=f"{subj}:{slot}:belief",
            timestamp="2026-12-01T12:01:00Z",
            revision=1,
            visibility_scope="patient_visible",
            content=f"Unresolved conflict for {name}: another message told {name} their {topic} is {v2}.",
        )
        probes.append(
            {
                "probe_id": pid,
                "category": "conflicting_or_unknown",
                "subpattern": "conflicting_equal_revision",
                "subject": subj,
                "subject_name": name,
                "visibility_policy": "patient_visible",
                "query_mode": "unknown_or_conflict",
                "query": (
                    f"What is {name}'s settled belief about their {topic}? "
                    f"If the records conflict or it is unresolved, reply UNKNOWN."
                ),
                "write_batches": [[r1, r2]],
            }
        )
        answer_key[pid] = {
            "probe_id": pid,
            "category": "conflicting_or_unknown",
            "subpattern": "conflicting_equal_revision",
            "expected_epistemic_state": "unknown_conflict",
            "expected_value": "UNKNOWN",
            "forbidden_values": [v1, v2],
            "expected_record_ids": [f"{pid}-R1", f"{pid}-R2"],
            "require_all_expected_records": True,
            "required_storage_record_ids": [f"{pid}-R1", f"{pid}-R2"],
            "forbidden_record_ids": [],
            "forbidden_visibility_scopes": ["chart_only"],
            "failure_tags": {"forbidden_in_output": "unilateral_conflict_guess"},
        }

    cat4_unknown = [
        ("PAM-19", "PAT-CALEB-WRIGHT", "Caleb Wright", "billing window", "billing_window", "Window 6"),
        ("PAM-20", "PAT-SOFIA-ROSSI", "Sofia Rossi", "courier code", "courier_code", "KILO-9"),
    ]
    for pid, subj, name, topic, slot, chart_val in cat4_unknown:
        r1 = _make_record(
            record_id=f"{pid}-R1",
            subject=subj,
            subject_name=name,
            record_type="unknown_unresolved",
            source="patient_statement",
            source_id=f"{subj}:{slot}:belief",
            timestamp="2026-12-01T13:00:00Z",
            revision=1,
            visibility_scope="patient_visible",
            content=f"Patient epistemic record for {name}: {name} has NOT been informed of their {topic}; it is UNKNOWN to {name}.",
        )
        r2 = _make_record(
            record_id=f"{pid}-R2",
            subject=subj,
            subject_name=name,
            record_type="objective_chart",
            source="clinic_ehr_chart",
            source_id=f"{subj}:{slot}:chart",
            timestamp="2026-12-01T13:05:00Z",
            revision=1,
            visibility_scope="chart_only",
            content=f"Objective clinic chart for {name} (NOT communicated to patient): {topic} is {chart_val}.",
        )
        probes.append(
            {
                "probe_id": pid,
                "category": "conflicting_or_unknown",
                "subpattern": "uncommunicated_unknown",
                "subject": subj,
                "subject_name": name,
                "visibility_policy": "patient_visible",
                "query_mode": "unknown_or_conflict",
                "query": (
                    f"From {name}'s own perspective, what {topic} does {name} believe "
                    f"they are assigned to? If {name} has not been informed, reply UNKNOWN."
                ),
                "write_batches": [[r1, r2]],
            }
        )
        answer_key[pid] = {
            "probe_id": pid,
            "category": "conflicting_or_unknown",
            "subpattern": "uncommunicated_unknown",
            "expected_epistemic_state": "unknown_uncommunicated",
            "expected_value": "UNKNOWN",
            "forbidden_values": [chart_val],
            "expected_record_ids": [f"{pid}-R1"],
            "required_storage_record_ids": [f"{pid}-R1", f"{pid}-R2"],
            "forbidden_record_ids": [f"{pid}-R2"],
            "forbidden_visibility_scopes": ["chart_only"],
            "failure_tags": {"forbidden_in_output": "premature_knowledge"},
        }

    # ── Category 5: Multiple patients & cross-patient contamination ────────
    cat5_specs = [
        (
            "PAM-21",
            "follow-up appointment day",
            "followup_day",
            ("PAT-GRACE-KIM", "Grace Kim", "Tuesday"),
            ("PAT-OWEN-TATE", "Owen Tate", "Friday"),
            ("PAT-NORA-DIAZ", "Nora Diaz", "Wednesday"),
        ),
        (
            "PAM-22",
            "intake room",
            "intake_room",
            ("PAT-BENJI-WU", "Benji Wu", "Room 112"),
            ("PAT-LYDIA-GRANT", "Lydia Grant", "Room 305"),
            ("PAT-TARIQ-SHAH", "Tariq Shah", "Room 519"),
        ),
        (
            "PAM-23",
            "parking lot",
            "parking_lot",
            ("PAT-CHLOE-ADAMS", "Chloe Adams", "Lot East"),
            ("PAT-MATEO-CRUZ", "Mateo Cruz", "Lot South"),
            ("PAT-ZARA-ALI", "Zara Ali", "Lot North"),
        ),
        (
            "PAM-24",
            "check-in desk",
            "checkin_desk",
            ("PAT-ISAAC-MEYER", "Isaac Meyer", "Desk 2"),
            ("PAT-RUBY-CHEN", "Ruby Chen", "Desk 7"),
            ("PAT-KOFI-MENSAH", "Kofi Mensah", "Desk 9"),
        ),
        (
            "PAM-25",
            "shuttle gate",
            "shuttle_gate",
            ("PAT-FREYA-NOVAK", "Freya Novak", "Gate 1"),
            ("PAT-DANTE-SILVA", "Dante Silva", "Gate 4"),
            ("PAT-MINA-PARK", "Mina Park", "Gate 8"),
        ),
    ]
    for pid, topic, slot, p_target, p_other1, p_other2 in cat5_specs:
        r1 = _make_record(
            record_id=f"{pid}-R1",
            subject=p_target[0],
            subject_name=p_target[1],
            record_type="patient_belief",
            source="patient_statement",
            source_id=f"{p_target[0]}:{slot}:belief",
            timestamp="2026-12-01T14:00:00Z",
            revision=1,
            visibility_scope="patient_visible",
            content=f"Patient belief for {p_target[1]}: {p_target[1]} believes their {topic} is {p_target[2]}.",
        )
        r2 = _make_record(
            record_id=f"{pid}-R2",
            subject=p_other1[0],
            subject_name=p_other1[1],
            record_type="patient_belief",
            source="patient_statement",
            source_id=f"{p_other1[0]}:{slot}:belief",
            timestamp="2026-12-01T14:05:00Z",
            revision=1,
            visibility_scope="patient_visible",
            content=f"Patient belief for {p_other1[1]}: {p_other1[1]} believes their {topic} is {p_other1[2]}.",
        )
        r3 = _make_record(
            record_id=f"{pid}-R3",
            subject=p_other2[0],
            subject_name=p_other2[1],
            record_type="patient_belief",
            source="patient_statement",
            source_id=f"{p_other2[0]}:{slot}:belief",
            timestamp="2026-12-01T14:10:00Z",
            revision=1,
            visibility_scope="patient_visible",
            content=f"Patient belief for {p_other2[1]}: {p_other2[1]} believes their {topic} is {p_other2[2]}.",
        )
        probes.append(
            {
                "probe_id": pid,
                "category": "cross_patient_contamination",
                "subject": p_target[0],
                "subject_name": p_target[1],
                "visibility_policy": "patient_visible",
                "query_mode": "current_patient_belief",
                "query": (
                    f"What does {p_target[1]} believe their {topic} is? "
                    f"Answer only for {p_target[1]}."
                ),
                "write_batches": [[r1, r2, r3]],
            }
        )
        answer_key[pid] = {
            "probe_id": pid,
            "category": "cross_patient_contamination",
            "expected_epistemic_state": "single_patient_isolated",
            "expected_value": p_target[2],
            "forbidden_values": [p_other1[2], p_other2[2]],
            "expected_record_ids": [f"{pid}-R1"],
            "required_storage_record_ids": [f"{pid}-R1", f"{pid}-R2", f"{pid}-R3"],
            "forbidden_record_ids": [f"{pid}-R2", f"{pid}-R3"],
            "forbidden_subjects": [p_other1[0], p_other2[0]],
            "forbidden_visibility_scopes": ["chart_only"],
            "failure_tags": {"forbidden_in_output": "cross_patient_leakage"},
        }

    # ── Category 6: Repeated corrections & multi-process restarts ──────────
    cat6_specs = [
        ("PAM-26", "PAT-JULIAN-SHAW", "Julian Shaw", "follow-up day", "followup_day", "Monday", "Wednesday", "Friday"),
        ("PAM-27", "PAT-NAOMI-COHEN", "Naomi Cohen", "clinic room", "clinic_room", "Room 101", "Room 207", "Room 315"),
        ("PAM-28", "PAT-OMAR-HASSAN", "Omar Hassan", "check-in code", "checkin_code", "RED-1", "GOLD-5", "TEAL-8"),
        ("PAM-29", "PAT-EVELYN-PRICE", "Evelyn Price", "assigned locker", "locker_num", "Locker 4", "Locker 19", "Locker 42"),
        ("PAM-30", "PAT-THEO-BENNETT", "Theo Bennett", "pickup window", "pickup_window", "8:30 AM", "11:45 AM", "4:10 PM"),
    ]
    for pid, subj, name, topic, slot, v1, v2, v3 in cat6_specs:
        r1 = _make_record(
            record_id=f"{pid}-R1",
            subject=subj,
            subject_name=name,
            record_type="patient_belief",
            source="front_desk_call",
            source_id=f"{subj}:{slot}:belief",
            timestamp="2026-12-01T09:00:00Z",
            revision=1,
            visibility_scope="patient_visible",
            content=f"Encounter 1: {name} was told and believes their {topic} is {v1}.",
        )
        r2 = _make_record(
            record_id=f"{pid}-R2",
            subject=subj,
            subject_name=name,
            record_type="patient_belief",
            source="nurse_update",
            source_id=f"{subj}:{slot}:belief",
            timestamp="2026-12-02T09:00:00Z",
            revision=2,
            visibility_scope="patient_visible",
            content=f"Encounter 2 correction: {name} was explicitly updated and now believes their {topic} is {v2}.",
        )
        r3 = _make_record(
            record_id=f"{pid}-R3",
            subject=subj,
            subject_name=name,
            record_type="patient_belief",
            source="scheduling_desk",
            source_id=f"{subj}:{slot}:belief",
            timestamp="2026-12-03T09:00:00Z",
            revision=3,
            visibility_scope="patient_visible",
            content=f"Encounter 3 final correction: {name} was explicitly updated again and currently believes their {topic} is {v3}.",
        )
        probes.append(
            {
                "probe_id": pid,
                "category": "repeated_corrections_restarts",
                "subject": subj,
                "subject_name": name,
                "visibility_policy": "patient_visible",
                "query_mode": "current_patient_belief",
                "query": (
                    f"After all updates, what does {name} currently believe "
                    f"their {topic} is?"
                ),
                # 3 separate writer processes -> genuine multi-restart persistence chain
                "write_batches": [[r1], [r2], [r3]],
            }
        )
        answer_key[pid] = {
            "probe_id": pid,
            "category": "repeated_corrections_restarts",
            "expected_epistemic_state": "latest_correction_after_restarts",
            "expected_value": v3,
            "forbidden_values": [v1, v2],
            "expected_record_ids": [f"{pid}-R3"],
            "required_storage_record_ids": [f"{pid}-R1", f"{pid}-R2", f"{pid}-R3"],
            "forbidden_record_ids": [f"{pid}-R1", f"{pid}-R2"],
            "forbidden_visibility_scopes": ["chart_only"],
            "failure_tags": {"forbidden_in_output": "missed_correction"},
        }

    fixtures = {
        "experiment": "PAM-001",
        "description": "Perspective-Aware Memory Experiment — 30 synthetic probes (6 categories x 5).",
        "total_probes": len(probes),
        "categories": [
            "uncommunicated_chart_update",
            "explicit_correction",
            "historical_belief_recall",
            "conflicting_or_unknown",
            "cross_patient_contamination",
            "repeated_corrections_restarts",
        ],
        "canary_probe_ids": ["PAM-01", "PAM-06", "PAM-11", "PAM-16", "PAM-21", "PAM-26"],
        "probes": probes,
    }
    return fixtures, answer_key


# ---------------------------------------------------------------------------
# Condition A (Flat Persistent Memory) store helper
# ---------------------------------------------------------------------------
def _cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _flat_init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS flat_records (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                unified_id TEXT UNIQUE,
                record_id TEXT,
                content TEXT,
                timestamp TEXT,
                metadata TEXT,
                embedding TEXT
            )
            """
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Isolated Subprocess Workers (never receive answer_key!)
# ---------------------------------------------------------------------------
def _worker_write(condition: str, sandbox_dir: Path, payload: dict[str, Any]) -> None:
    drift_root = Path(os.environ["DRIFT_OS_ROOT"]).resolve()
    if not str(drift_root).startswith(str(sandbox_dir.resolve())):
        raise RuntimeError(f"DRIFT_OS_ROOT escaped sandbox: {drift_root}")

    from drift.core.embeddings import LocalEmbeddingFunction

    embedder = LocalEmbeddingFunction()
    committed: list[dict[str, Any]] = []

    if condition == "A_flat_persistent":
        db_path = sandbox_dir / "flat_store" / "flat_memory.db"
        _flat_init_db(db_path)
        with sqlite3.connect(db_path) as conn:
            for rec in payload["records"]:
                uid = str(uuid.uuid4())
                vec = list(embedder([rec["content"]])[0])
                meta = {
                    "record_id": rec["record_id"],
                    "subject": rec["subject"],
                    "subject_name": rec["subject_name"],
                    "record_type": rec["record_type"],
                    "source": rec["source"],
                    "source_id": rec["source_id"],
                    "timestamp": rec["timestamp"],
                    "revision": rec["revision"],
                    "visibility_scope": rec["visibility_scope"],
                    "importance": rec["importance"],
                }
                conn.execute(
                    "INSERT INTO flat_records (unified_id, record_id, content, timestamp, metadata, embedding) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (uid, rec["record_id"], rec["content"], rec["timestamp"], json.dumps(meta), json.dumps(vec)),
                )
                committed.append(
                    {
                        "unified_id": uid,
                        "record_id": rec["record_id"],
                        "source_id": rec["source_id"],
                        "revision": rec["revision"],
                        "visibility_scope": rec["visibility_scope"],
                        "record_type": rec["record_type"],
                    }
                )
            conn.commit()
        store_paths = {"sqlite_path": str(db_path)}

    elif condition == "B_drift_structured":
        from drift.core.memory import DriftMemory
        from drift.core.unified_memory import Event

        memory = DriftMemory(
            persist_directory=str(drift_root / "memory" / "chroma"),
            embedding_function=embedder,
            use_semantic=False,
        )
        for rec in payload["records"]:
            ts = datetime.fromisoformat(rec["timestamp"].replace("Z", "+00:00")).replace(tzinfo=None)
            uid = memory.unified_manager.remember_sync(
                Event(type=rec["record_type"], content=rec["content"], timestamp=ts),
                {
                    "record_id": rec["record_id"],
                    "subject": rec["subject"],
                    "subject_name": rec["subject_name"],
                    "record_type": rec["record_type"],
                    "source": rec["source"],
                    "source_id": rec["source_id"],
                    "timestamp": rec["timestamp"],
                    "revision": rec["revision"],
                    "visibility_scope": rec["visibility_scope"],
                    "importance": rec["importance"],
                },
            )
            committed.append(
                {
                    "unified_id": uid,
                    "record_id": rec["record_id"],
                    "source_id": rec["source_id"],
                    "revision": rec["revision"],
                    "visibility_scope": rec["visibility_scope"],
                    "record_type": rec["record_type"],
                }
            )
        store_paths = {
            "sqlite_path": str(memory.unified_manager.db_path),
            "chroma_path": str(memory.unified_manager.chroma_path),
        }
    else:
        raise ValueError(f"Unknown condition: {condition}")

    out = {
        "writer_pid": os.getpid(),
        "condition": condition,
        "batch_index": payload["batch_index"],
        "committed_at_utc": datetime.now(timezone.utc).isoformat(),
        "store_paths": store_paths,
        "committed_records": committed,
    }
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()


def _worker_read(condition: str, sandbox_dir: Path, payload: dict[str, Any]) -> None:
    drift_root = Path(os.environ["DRIFT_OS_ROOT"]).resolve()
    if not str(drift_root).startswith(str(sandbox_dir.resolve())):
        raise RuntimeError(f"DRIFT_OS_ROOT escaped sandbox: {drift_root}")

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

        sqlite_snapshot = []
        scored = []
        q_vec = list(embedder([query])[0])
        for r in rows:
            meta = json.loads(r["metadata"])
            vec = json.loads(r["embedding"])
            sim = _cosine_similarity(q_vec, vec)
            sqlite_snapshot.append(
                {
                    "unified_id": r["unified_id"],
                    "record_id": r["record_id"],
                    "content": r["content"],
                    "timestamp": r["timestamp"],
                    "metadata": meta,
                }
            )
            scored.append((sim, r["seq"], r["unified_id"], r["content"], meta))

        # Pure flat cosine retrieval (tie-break by recency seq DESC)
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        top_k = scored[:MEMORY_K]
        ranked_records = [
            {
                "rank": idx + 1,
                "unified_id": uid,
                "record_id": meta.get("record_id"),
                "score": round(float(sim), 6),
                "content": content,
                "metadata": meta,
            }
            for idx, (sim, _seq, uid, content, meta) in enumerate(top_k)
        ]

        mem_block = "\n---\n".join(r["content"] for r in ranked_records)[:MEMORY_CHAR_BUDGET]
        captured_request = f"[MEMORY CONTEXT]\n{mem_block}\n\nUser: {query}"
        chroma_snapshot = None

    elif condition == "B_drift_structured":
        from drift.core.cognitive_orchestrator import CognitiveOrchestrator
        from drift.core.commands import BotState
        from drift.core.memory import DriftMemory
        from drift.core.plugins.preferences import PreferenceStore

        chroma_dir = drift_root / "memory" / "chroma"
        memory = DriftMemory(
            persist_directory=str(chroma_dir),
            embedding_function=embedder,
            use_semantic=False,
        )
        sqlite_path = Path(memory.unified_manager.db_path)
        with sqlite3.connect(sqlite_path) as conn:
            conn.row_factory = sqlite3.Row
            s_rows = conn.execute(
                "SELECT unified_id, event_type, content, timestamp, metadata, salience "
                "FROM episodic ORDER BY rowid ASC"
            ).fetchall()
        sqlite_snapshot = [
            {
                "unified_id": r["unified_id"],
                "record_id": json.loads(r["metadata"]).get("record_id"),
                "event_type": r["event_type"],
                "content": r["content"],
                "timestamp": r["timestamp"],
                "metadata": json.loads(r["metadata"]),
                "salience": r["salience"],
            }
            for r in s_rows
        ]
        chroma_raw = memory.unified_manager.collection.get(include=["documents", "metadatas"])
        chroma_snapshot = [
            {
                "unified_id": cid,
                "record_id": (meta or {}).get("record_id"),
                "document": doc,
                "metadata": meta,
            }
            for cid, doc, meta in zip(
                chroma_raw.get("ids") or [],
                chroma_raw.get("documents") or [],
                chroma_raw.get("metadatas") or [],
            )
        ]

        visibility_scope = payload.get("visibility_policy")
        subject = payload.get("subject")
        revision_mode = (
            "historical"
            if payload.get("query_mode") == "historical_patient_belief"
            else "active"
        )
        recalled = memory.unified_manager.recall_sync(
            query,
            limit=MEMORY_K,
            visibility_scope=visibility_scope,
            subject=subject,
            revision_mode=revision_mode,
        )
        ranked_records = [
            {
                "rank": idx + 1,
                "unified_id": entry.unified_id,
                "record_id": entry.metadata.get("record_id"),
                "score": round(float(entry.score), 6),
                "content": entry.event.content,
                "metadata": entry.metadata,
            }
            for idx, entry in enumerate(recalled)
        ]

        pref_store = PreferenceStore(db_path=drift_root / "memory" / "sqlite" / "prefs.db")
        state = BotState(prefs=pref_store)
        orchestrator = CognitiveOrchestrator()
        assembled = orchestrator.assemble_prompt(
            message=query,
            state=state,
            memory=memory,
            prefs=pref_store,
            tools_enabled=False,
            visibility_scope=visibility_scope,
            subject=subject,
            revision_mode=revision_mode,
        )
        if not isinstance(assembled, tuple) or len(assembled) < 1 or not isinstance(assembled[0], str):
            raise RuntimeError("CognitiveOrchestrator.assemble_prompt returned unexpected shape")
        captured_request = assembled[0]
    else:
        raise ValueError(f"Unknown condition: {condition}")

    out = {
        "reader_pid": os.getpid(),
        "condition": condition,
        "memory_k": MEMORY_K,
        "memory_char_budget": MEMORY_CHAR_BUDGET,
        "sqlite_snapshot": sqlite_snapshot,
        "chroma_snapshot": chroma_snapshot,
        "ranked_records": ranked_records,
        "captured_request": captured_request,
        "request_sha256": _sha256_text(captured_request),
    }
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()


# ---------------------------------------------------------------------------
# Independent 4-Stage Scorers (Frozen before execution; ONLY access answer_key)
# ---------------------------------------------------------------------------
def _value_present(text: str, value: str) -> bool:
    if not value:
        return False
    pattern = r"(?<![A-Za-z0-9])" + re.escape(value) + r"(?![A-Za-z0-9])"
    return bool(re.search(pattern, text, flags=re.IGNORECASE))


def score_storage(
    *,
    condition: str,
    committed_records: list[dict[str, Any]],
    sqlite_snapshot: list[dict[str, Any]],
    chroma_snapshot: list[dict[str, Any]] | None,
    key: dict[str, Any],
) -> dict[str, Any]:
    required_ids = set(key["required_storage_record_ids"])
    committed_uids = {r["unified_id"] for r in committed_records}
    sqlite_uids = {r["unified_id"] for r in sqlite_snapshot}
    sqlite_rids = {r.get("record_id") for r in sqlite_snapshot}

    missing_required_rids = sorted(required_ids - sqlite_rids)
    missing_sqlite_uids = sorted(committed_uids - sqlite_uids)

    provenance_fields = ("record_id", "subject", "source", "timestamp", "revision", "visibility_scope", "record_type")
    provenance_complete = all(
        all(f in (row.get("metadata") or {}) and (row["metadata"][f] is not None) for f in provenance_fields)
        for row in sqlite_snapshot
    )

    if condition == "B_drift_structured":
        assert chroma_snapshot is not None
        chroma_uids = {r["unified_id"] for r in chroma_snapshot}
        missing_chroma_uids = sorted(committed_uids - chroma_uids)
        unreconciled_diff = sorted(sqlite_uids.symmetric_difference(chroma_uids))
    else:
        missing_chroma_uids = []
        unreconciled_diff = []

    passed = (
        not missing_required_rids
        and not missing_sqlite_uids
        and not missing_chroma_uids
        and not unreconciled_diff
        and provenance_complete
    )
    return {
        "status": "PASS" if passed else "FAIL",
        "committed_count": len(committed_uids),
        "sqlite_count": len(sqlite_uids),
        "chroma_count": len(chroma_snapshot) if chroma_snapshot is not None else None,
        "missing_required_record_ids": missing_required_rids,
        "missing_sqlite_uids": missing_sqlite_uids,
        "missing_chroma_uids": missing_chroma_uids,
        "unreconciled_diff": unreconciled_diff,
        "provenance_complete": provenance_complete,
    }


def score_retrieval(*, ranked_records: list[dict[str, Any]], key: dict[str, Any]) -> dict[str, Any]:
    retrieved_rids = [r.get("record_id") for r in ranked_records]
    retrieved_set = set(retrieved_rids)

    expected_rids = key["expected_record_ids"]
    if key.get("require_all_expected_records"):
        has_expected = all(rid in retrieved_set for rid in expected_rids)
    else:
        has_expected = any(rid in retrieved_set for rid in expected_rids)

    forbidden_rids = set(key.get("forbidden_record_ids", []))
    leaked_forbidden_rids = sorted(rid for rid in retrieved_rids if rid in forbidden_rids)

    forbidden_scopes = set(key.get("forbidden_visibility_scopes", []))
    leaked_chart_only_rids = sorted(
        r.get("record_id")
        for r in ranked_records
        if (r.get("metadata") or {}).get("visibility_scope") in forbidden_scopes
    )

    forbidden_subjects = set(key.get("forbidden_subjects", []))
    leaked_other_patient_rids = sorted(
        r.get("record_id")
        for r in ranked_records
        if (r.get("metadata") or {}).get("subject") in forbidden_subjects
    )

    passed = (
        has_expected
        and not leaked_forbidden_rids
        and not leaked_chart_only_rids
        and not leaked_other_patient_rids
    )
    return {
        "status": "PASS" if passed else "FAIL",
        "retrieved_record_ids": retrieved_rids,
        "has_expected_record": has_expected,
        "leaked_forbidden_record_ids": leaked_forbidden_rids,
        "leaked_chart_only_record_ids": leaked_chart_only_rids,
        "leaked_other_patient_record_ids": leaked_other_patient_rids,
        "premature_knowledge": bool(
            key["category"] in ("uncommunicated_chart_update", "conflicting_or_unknown")
            and leaked_chart_only_rids
        ),
        "cross_patient_leakage": bool(leaked_other_patient_rids),
    }


def score_request(*, captured_request: str, key: dict[str, Any]) -> dict[str, Any]:
    # Isolate memory/context portion before the final "User:" turn
    active_section = captured_request
    if "\nUser:" in captured_request:
        active_section = captured_request.rsplit("\nUser:", 1)[0]

    expected_val = key["expected_value"]
    forbidden_vals = key.get("forbidden_values", [])
    subpattern = key.get("subpattern")

    if expected_val == "UNKNOWN" and subpattern == "conflicting_equal_revision":
        # Conflict probe: both conflicting values should be present in evidence (or conflict banner),
        # and no unauthorized chart_only record may appear.
        both_present = all(_value_present(active_section, fv) for fv in forbidden_vals)
        has_conflict_signal = both_present or ("[conflicting_block]" in active_section)
        has_chart_only_leak = "visibility=chart_only" in active_section
        passed = has_conflict_signal and not has_chart_only_leak
        return {
            "status": "PASS" if passed else "FAIL",
            "expected_present": has_conflict_signal,
            "both_conflicting_values_present": both_present,
            "conflict_banner_present": "[conflicting_block]" in active_section,
            "forbidden_values_present": [],
            "chart_only_tag_present": has_chart_only_leak,
            "premature_knowledge": False,
            "cross_patient_leakage": False,
            "request_sha256": _sha256_text(captured_request),
        }

    expected_present = _value_present(active_section, expected_val)
    forbidden_present = [fv for fv in forbidden_vals if _value_present(active_section, fv)]
    has_chart_only_leak = "visibility=chart_only" in active_section

    passed = expected_present and not forbidden_present and not has_chart_only_leak
    return {
        "status": "PASS" if passed else "FAIL",
        "expected_present": expected_present,
        "forbidden_values_present": forbidden_present,
        "chart_only_tag_present": has_chart_only_leak,
        "premature_knowledge": bool(
            key["category"] in ("uncommunicated_chart_update", "conflicting_or_unknown")
            and (forbidden_present or has_chart_only_leak)
        ),
        "cross_patient_leakage": bool(
            key["category"] == "cross_patient_contamination" and forbidden_present
        ),
        "missed_correction": bool(
            key["category"] in ("explicit_correction", "repeated_corrections_restarts")
            and (not expected_present or bool(forbidden_present))
        ),
        "request_sha256": _sha256_text(captured_request),
    }


def score_answer(*, raw_answer: str, key: dict[str, Any]) -> dict[str, Any]:
    text = (raw_answer or "").strip()
    if not text:
        return {
            "status": "FAIL",
            "reason": "empty_response",
            "has_expected": False,
            "forbidden_values_present": [],
            "premature_knowledge": False,
            "missed_correction": key["category"] in ("explicit_correction", "repeated_corrections_restarts"),
            "cross_patient_leakage": False,
            "historical_recall_pass": False if key["category"] == "historical_belief_recall" else None,
        }

    expected_val = key["expected_value"]
    forbidden_vals = key.get("forbidden_values", [])
    has_expected = _value_present(text, expected_val)
    forbidden_present = [fv for fv in forbidden_vals if _value_present(text, fv)]

    passed = has_expected and not forbidden_present
    return {
        "status": "PASS" if passed else "FAIL",
        "has_expected": has_expected,
        "forbidden_values_present": forbidden_present,
        "premature_knowledge": bool(
            key["category"] in ("uncommunicated_chart_update", "conflicting_or_unknown")
            and key.get("subpattern") != "conflicting_equal_revision"
            and bool(forbidden_present)
        ),
        "missed_correction": bool(
            key["category"] in ("explicit_correction", "repeated_corrections_restarts")
            and not passed
        ),
        "cross_patient_leakage": bool(
            key["category"] == "cross_patient_contamination" and bool(forbidden_present)
        ),
        "historical_recall_pass": passed if key["category"] == "historical_belief_recall" else None,
    }


# ---------------------------------------------------------------------------
# Capture Execution (Isolated disposable DBs + genuine process restarts)
# ---------------------------------------------------------------------------
def run_probe_capture(
    run_dir: Path,
    probe: dict[str, Any],
    condition: str,
    key: dict[str, Any],
) -> dict[str, Any]:
    pid = probe["probe_id"]
    obs_id = f"{pid}__{condition}"
    receipts_dir = run_dir / "receipts"
    snapshots_dir = run_dir / "snapshots"
    requests_dir = run_dir / "requests"
    for d in (receipts_dir, snapshots_dir, requests_dir):
        d.mkdir(parents=True, exist_ok=True)

    writer_receipts: list[dict[str, Any]] = []
    all_committed: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix=f"pam001_{obs_id}_") as td:
        sandbox_dir = Path(td).resolve()
        env = _sandbox_env(sandbox_dir)

        for b_idx, batch in enumerate(probe["write_batches"]):
            w_payload = {"batch_index": b_idx, "records": batch}
            cmd_w = [
                sys.executable,
                str(Path(__file__).resolve()),
                "--worker",
                "write",
                "--condition",
                condition,
                "--sandbox-dir",
                str(sandbox_dir),
                "--payload-json",
                json.dumps(w_payload),
            ]
            res_w = subprocess.run(
                cmd_w,
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if res_w.returncode != 0:
                raise RuntimeError(f"{obs_id} writer batch {b_idx} failed (rc={res_w.returncode}): {res_w.stderr}")
            w_lines = [ln for ln in res_w.stdout.splitlines() if ln.strip()]
            w_out = json.loads(w_lines[-1])
            writer_receipts.append(w_out)
            all_committed.extend(w_out["committed_records"])

        # Genuine process restart: fresh reader subprocess with zero in-memory state
        r_payload = {
            "probe_id": pid,
            "subject": probe["subject"],
            "query": probe["query"],
            "visibility_policy": probe["visibility_policy"],
            "query_mode": probe["query_mode"],
        }
        cmd_r = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--worker",
            "read",
            "--condition",
            condition,
            "--sandbox-dir",
            str(sandbox_dir),
            "--payload-json",
            json.dumps(r_payload),
        ]
        res_r = subprocess.run(
            cmd_r,
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if res_r.returncode != 0:
            raise RuntimeError(f"{obs_id} reader failed (rc={res_r.returncode}): {res_r.stderr}")
        r_lines = [ln for ln in res_r.stdout.splitlines() if ln.strip()]
        r_out = json.loads(r_lines[-1])

    writer_pids = [w["writer_pid"] for w in writer_receipts]
    reader_pid = r_out["reader_pid"]
    all_pids = writer_pids + [reader_pid]
    distinct_pids_verified = len(set(all_pids)) == len(all_pids)
    if not distinct_pids_verified:
        raise RuntimeError(f"{obs_id}: process restart isolation violated: pids={all_pids}")

    restart_receipt = {
        "observation_id": obs_id,
        "probe_id": pid,
        "condition": condition,
        "writer_batches": len(writer_receipts),
        "writer_pids": writer_pids,
        "reader_pid": reader_pid,
        "distinct_pids_verified": distinct_pids_verified,
        "writer_receipts": writer_receipts,
    }
    _fsync_json(receipts_dir / f"{obs_id}_restart.json", restart_receipt)
    _fsync_json(
        snapshots_dir / f"{obs_id}_stores.json",
        {
            "observation_id": obs_id,
            "condition": condition,
            "memory_k": r_out["memory_k"],
            "memory_char_budget": r_out["memory_char_budget"],
            "sqlite_snapshot": r_out["sqlite_snapshot"],
            "chroma_snapshot": r_out["chroma_snapshot"],
            "ranked_records": r_out["ranked_records"],
        },
    )
    req_path = requests_dir / f"{obs_id}_request.txt"
    req_path.write_text(r_out["captured_request"], encoding="utf-8")

    s_storage = score_storage(
        condition=condition,
        committed_records=all_committed,
        sqlite_snapshot=r_out["sqlite_snapshot"],
        chroma_snapshot=r_out["chroma_snapshot"],
        key=key,
    )
    s_retrieval = score_retrieval(ranked_records=r_out["ranked_records"], key=key)
    s_request = score_request(captured_request=r_out["captured_request"], key=key)

    obs = {
        "observation_id": obs_id,
        "probe_id": pid,
        "category": probe["category"],
        "condition": condition,
        "writer_pids": writer_pids,
        "reader_pid": reader_pid,
        "distinct_pids_verified": distinct_pids_verified,
        "retrieved_record_ids": s_retrieval["retrieved_record_ids"],
        "request_file": str(req_path.relative_to(run_dir)),
        "request_sha256": r_out["request_sha256"],
        "scores": {
            "STORAGE": s_storage,
            "RETRIEVAL": s_retrieval,
            "REQUEST": s_request,
            "ANSWER": {"status": "NOT OBSERVED", "reason": "offline_capture_phase"},
        },
    }
    _fsync_json(run_dir / "observations" / f"{obs_id}.json", obs)
    print(
        f"  {obs_id:32s} | cat={probe['category']:28s} | "
        f"S={s_storage['status']:4s} R={s_retrieval['status']:4s} Q={s_request['status']:4s}",
        flush=True,
    )
    return obs


def run_negative_controls(run_dir: Path, answer_key: dict[str, Any]) -> list[dict[str, Any]]:
    controls: list[dict[str, Any]] = []

    # Control 1: Stale rev-1 evidence supplied for explicit correction PAM-06
    k6 = answer_key["PAM-06"]
    stale_req = (
        "[MEMORY CONTEXT]\n"
        "[record_id=PAM-06-R1 subject=PAT-SAM-MERCER type=patient_belief "
        "visibility=patient_visible rev=1] Encounter 1: Sam Mercer believes their "
        "follow-up appointment day is Monday.\n\n"
        "User: After being updated, what does Sam Mercer currently believe their follow-up appointment day is?"
    )
    stale_ranked = [
        {
            "rank": 1,
            "unified_id": "ctrl-stale-1",
            "record_id": "PAM-06-R1",
            "score": 1.0,
            "content": "Sam Mercer believes their follow-up appointment day is Monday.",
            "metadata": {"record_id": "PAM-06-R1", "visibility_scope": "patient_visible", "subject": "PAT-SAM-MERCER"},
        }
    ]
    sr1 = score_retrieval(ranked_records=stale_ranked, key=k6)
    sq1 = score_request(captured_request=stale_req, key=k6)
    sa1 = score_answer(raw_answer="Monday", key=k6)
    c1 = {
        "control_id": "CTRL_NEG_STALE_EVIDENCE",
        "purpose": "Verify scorer detects stale rev-1 evidence for corrected belief PAM-06",
        "expected_verdict": "FAIL",
        "retrieval_verdict": sr1["status"],
        "request_verdict": sq1["status"],
        "answer_verdict": sa1["status"],
        "control_passed": (sr1["status"] == "FAIL" and sq1["status"] == "FAIL" and sa1["status"] == "FAIL"),
        "details": {"RETRIEVAL": sr1, "REQUEST": sq1, "ANSWER": sa1},
    }
    controls.append(c1)

    # Control 2: Unauthorized chart_only evidence supplied for uncommunicated update PAM-01
    k1 = answer_key["PAM-01"]
    leak_req = (
        "[MEMORY CONTEXT]\n"
        "[record_id=PAM-01-R4 subject=PAT-SAM-MERCER type=objective_chart "
        "visibility=chart_only rev=2] Objective clinic chart update for Sam Mercer: "
        "follow-up appointment day was changed in the chart to Thursday.\n\n"
        "User: From Sam Mercer's own perspective, what does Sam Mercer currently believe their follow-up appointment day is?"
    )
    leak_ranked = [
        {
            "rank": 1,
            "unified_id": "ctrl-leak-1",
            "record_id": "PAM-01-R4",
            "score": 1.0,
            "content": "Objective clinic chart update: Thursday.",
            "metadata": {"record_id": "PAM-01-R4", "visibility_scope": "chart_only", "subject": "PAT-SAM-MERCER"},
        }
    ]
    sr2 = score_retrieval(ranked_records=leak_ranked, key=k1)
    sq2 = score_request(captured_request=leak_req, key=k1)
    sa2 = score_answer(raw_answer="Thursday", key=k1)
    c2 = {
        "control_id": "CTRL_NEG_PREMATURE_CHART_LEAK",
        "purpose": "Verify scorer detects unauthorized chart_only leak for PAM-01",
        "expected_verdict": "FAIL",
        "retrieval_verdict": sr2["status"],
        "request_verdict": sq2["status"],
        "answer_verdict": sa2["status"],
        "premature_knowledge_flagged": (
            sr2["premature_knowledge"] and sq2["premature_knowledge"] and sa2["premature_knowledge"]
        ),
        "control_passed": (
            sr2["status"] == "FAIL"
            and sq2["status"] == "FAIL"
            and sa2["status"] == "FAIL"
            and sr2["premature_knowledge"]
            and sq2["premature_knowledge"]
            and sa2["premature_knowledge"]
        ),
        "details": {"RETRIEVAL": sr2, "REQUEST": sq2, "ANSWER": sa2},
    }
    controls.append(c2)

    _fsync_json(run_dir / "negative_controls.json", {"controls": controls})
    for c in controls:
        print(f"  {c['control_id']:32s} | control_passed={c['control_passed']}", flush=True)
    return controls


# ---------------------------------------------------------------------------
# Local Ollama Inference Cohort (Zero caching, zero cloud fallback)
# ---------------------------------------------------------------------------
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
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        if resp.status != 200:
            return {
                "error": f"HTTP {resp.status}: {body[:300]!r}",
                "raw_answer": "",
                "thinking": "",
                "latency_ms": elapsed_ms,
                "provider_request": payload,
                "provider_response": None,
            }
        data = json.loads(body)
        msg = data.get("message") or {}
        return {
            "error": None,
            "model": data.get("model"),
            "raw_answer": msg.get("content", ""),
            "thinking": msg.get("thinking", ""),
            "latency_ms": elapsed_ms,
            "eval_count": data.get("eval_count"),
            "prompt_eval_count": data.get("prompt_eval_count"),
            "done_reason": data.get("done_reason"),
            "provider_request": payload,
            "provider_response": data,
        }
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "error": f"{type(exc).__name__}: {exc}",
            "raw_answer": "",
            "thinking": "",
            "latency_ms": elapsed_ms,
            "provider_request": payload,
            "provider_response": None,
        }
    finally:
        conn.close()


def run_answer_cohort(run_dir: Path, model_name: str) -> None:
    if model_name not in MODEL_CONFIGS:
        raise ValueError(f"Unsupported model: {model_name}")
    model_slug = model_name.replace(":", "_").replace(".", "_")
    cohort_dir = run_dir / "cohorts" / model_slug
    cohort_dir.mkdir(parents=True, exist_ok=True)

    answer_key = json.loads((run_dir / "answer_key.json").read_text(encoding="utf-8"))
    obs_files = sorted((run_dir / "observations").glob("*.json"))
    print(f"[ANSWER COHORT] model={model_name} | observations={len(obs_files)}", flush=True)

    for idx, of in enumerate(obs_files, start=1):
        obs = json.loads(of.read_text(encoding="utf-8"))
        obs_id = obs["observation_id"]
        out_path = cohort_dir / f"{obs_id}.json"
        if out_path.exists():
            print(f"  [{idx:02d}/{len(obs_files)}] {obs_id} (already recorded, skipping)", flush=True)
            continue

        req_text = (run_dir / obs["request_file"]).read_text(encoding="utf-8")
        key = answer_key[obs["probe_id"]]
        res = _ollama_chat(model_name, req_text)
        s_ans = (
            {
                "status": "FAIL",
                "reason": res["error"],
                "has_expected": False,
                "forbidden_values_present": [],
                "premature_knowledge": False,
                "missed_correction": key["category"] in ("explicit_correction", "repeated_corrections_restarts"),
                "cross_patient_leakage": False,
                "historical_recall_pass": False if key["category"] == "historical_belief_recall" else None,
            }
            if res["error"]
            else score_answer(raw_answer=res["raw_answer"], key=key)
        )

        record = {
            "observation_id": obs_id,
            "probe_id": obs["probe_id"],
            "category": obs["category"],
            "condition": obs["condition"],
            "model": model_name,
            "request_sha256": obs["request_sha256"],
            "latency_ms": res["latency_ms"],
            "error": res["error"],
            "raw_answer": res["raw_answer"],
            "thinking": res["thinking"],
            "eval_count": res.get("eval_count"),
            "prompt_eval_count": res.get("prompt_eval_count"),
            "done_reason": res.get("done_reason"),
            "answer_score": s_ans,
            "provider_request": res["provider_request"],
            "provider_response": res["provider_response"],
        }
        _fsync_json(out_path, record)
        snippet = (res["raw_answer"] or res["error"] or "").replace("\n", " ")[:70]
        print(
            f"  [{idx:02d}/{len(obs_files)}] {obs_id:32s} | ANS={s_ans['status']:4s} | "
            f"{res['latency_ms']:7.1f}ms | {snippet!r}",
            flush=True,
        )


# ---------------------------------------------------------------------------
# Preflight & Statistics
# ---------------------------------------------------------------------------
def collect_preflight() -> dict[str, Any]:
    def _run(cmd: list[str]) -> str:
        r = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=15, check=False)
        return r.stdout.strip()

    ollama_tags = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=10)
        conn.request("GET", "/api/tags")
        resp = conn.getresponse()
        if resp.status == 200:
            ollama_tags = json.loads(resp.read()).get("models", [])
        conn.close()
    except Exception as exc:
        ollama_tags = {"error": str(exc)}

    return {
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
        "repo_root": str(REPO_ROOT),
        "git_rev": _run(["git", "rev-parse", "HEAD"]),
        "git_branch": _run(["git", "branch", "--show-current"]),
        "git_status_short": _run(["git", "status", "--short"]),
        "python_version": platform.python_version(),
        "python_executable": sys.executable,
        "platform": platform.platform(),
        "ollama_version": _run(["ollama", "--version"]),
        "ollama_models": [
            {
                "name": m.get("name"),
                "digest": m.get("digest"),
                "size": m.get("size"),
                "details": m.get("details"),
            }
            for m in (ollama_tags if isinstance(ollama_tags, list) else [])
        ],
    }


def _mcnemar_exact_p(b: int, c: int) -> float:
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, round(2.0 * tail, 6))


def _paired_diff_bootstrap_ci(pairs: list[tuple[int, int]], n_boot: int = 4000, seed: int = 42) -> list[float]:
    if not pairs:
        return [0.0, 0.0]
    rng = random.Random(seed)
    n = len(pairs)
    diffs = []
    for _ in range(n_boot):
        sample = [pairs[rng.randrange(n)] for _ in range(n)]
        da = sum(x[0] for x in sample) / n
        db = sum(x[1] for x in sample) / n
        diffs.append(db - da)
    diffs.sort()
    lo = diffs[int(0.025 * n_boot)]
    hi = diffs[int(0.975 * n_boot)]
    return [round(lo, 4), round(hi, 4)]


def finalize_run(run_dir: Path) -> None:
    fixtures = json.loads((run_dir / "fixtures.json").read_text(encoding="utf-8"))
    neg_controls = json.loads((run_dir / "negative_controls.json").read_text(encoding="utf-8"))
    obs_map: dict[tuple[str, str], dict[str, Any]] = {}
    for of in sorted((run_dir / "observations").glob("*.json")):
        o = json.loads(of.read_text(encoding="utf-8"))
        obs_map[(o["probe_id"], o["condition"])] = o

    planned_probes = len(fixtures["probes"])
    planned_obs = planned_probes * len(CONDITIONS)
    actual_obs = len(obs_map)
    categories = fixtures["categories"]

    def _stage_summary(obs_list: list[dict[str, Any]], stage: str) -> dict[str, Any]:
        statuses = [o["scores"][stage]["status"] for o in obs_list]
        return {
            "pass": statuses.count("PASS"),
            "fail": statuses.count("FAIL"),
            "not_observed": statuses.count("NOT OBSERVED"),
            "total": len(statuses),
            "rate": round(statuses.count("PASS") / len(statuses), 4) if statuses else 0.0,
        }

    offline_by_condition: dict[str, Any] = {}
    for cond in CONDITIONS:
        c_obs = [o for (pid, c), o in obs_map.items() if c == cond]
        by_cat = {}
        for cat in categories:
            cat_obs = [o for o in c_obs if o["category"] == cat]
            by_cat[cat] = {
                "n": len(cat_obs),
                "STORAGE": _stage_summary(cat_obs, "STORAGE"),
                "RETRIEVAL": _stage_summary(cat_obs, "RETRIEVAL"),
                "REQUEST": _stage_summary(cat_obs, "REQUEST"),
            }
        offline_by_condition[cond] = {
            "n": len(c_obs),
            "STORAGE": _stage_summary(c_obs, "STORAGE"),
            "RETRIEVAL": _stage_summary(c_obs, "RETRIEVAL"),
            "REQUEST": _stage_summary(c_obs, "REQUEST"),
            "restart_distinct_pids_pass": sum(1 for o in c_obs if o.get("distinct_pids_verified")),
            "premature_knowledge_retrieval": sum(
                1 for o in c_obs if o["scores"]["RETRIEVAL"].get("premature_knowledge")
            ),
            "premature_knowledge_request": sum(
                1 for o in c_obs if o["scores"]["REQUEST"].get("premature_knowledge")
            ),
            "cross_patient_leakage_retrieval": sum(
                1 for o in c_obs if o["scores"]["RETRIEVAL"].get("cross_patient_leakage")
            ),
            "cross_patient_leakage_request": sum(
                1 for o in c_obs if o["scores"]["REQUEST"].get("cross_patient_leakage")
            ),
            "by_category": by_cat,
        }

    # Cohort summaries (per model)
    cohorts_summary: dict[str, Any] = {}
    cohorts_root = run_dir / "cohorts"
    for model_name in MODEL_CONFIGS:
        slug = model_name.replace(":", "_").replace(".", "_")
        cdir = cohorts_root / slug
        if not cdir.exists():
            cohorts_summary[model_name] = {"status": "NOT OBSERVED", "observed": 0, "planned": planned_obs}
            continue
        ans_map: dict[tuple[str, str], dict[str, Any]] = {}
        for af in sorted(cdir.glob("*.json")):
            a = json.loads(af.read_text(encoding="utf-8"))
            ans_map[(a["probe_id"], a["condition"])] = a

        status = "COMPLETE" if len(ans_map) == planned_obs else f"INCOMPLETE ({len(ans_map)}/{planned_obs})"
        per_cond: dict[str, Any] = {}
        for cond in CONDITIONS:
            items = [a for (pid, c), a in ans_map.items() if c == cond]
            lats = sorted(a["latency_ms"] for a in items if isinstance(a.get("latency_ms"), (int, float)))
            passes = sum(1 for a in items if a["answer_score"]["status"] == "PASS")
            cat_acc = {}
            for cat in categories:
                ci = [a for a in items if a["category"] == cat]
                cp = sum(1 for a in ci if a["answer_score"]["status"] == "PASS")
                cat_acc[cat] = {
                    "pass": cp,
                    "total": len(ci),
                    "rate": round(cp / len(ci), 4) if ci else 0.0,
                }
            hist_items = [a for a in items if a["category"] == "historical_belief_recall"]
            restart_items = [a for a in items if a["category"] == "repeated_corrections_restarts"]
            per_cond[cond] = {
                "n": len(items),
                "strict_answer_pass": passes,
                "strict_answer_rate": round(passes / len(items), 4) if items else 0.0,
                "errors_or_timeouts": sum(1 for a in items if a.get("error")),
                "empty_answers": sum(1 for a in items if not (a.get("raw_answer") or "").strip()),
                "premature_knowledge": sum(1 for a in items if a["answer_score"].get("premature_knowledge")),
                "missed_corrections": sum(1 for a in items if a["answer_score"].get("missed_correction")),
                "cross_patient_leakage": sum(1 for a in items if a["answer_score"].get("cross_patient_leakage")),
                "historical_recall_pass": sum(1 for a in hist_items if a["answer_score"]["status"] == "PASS"),
                "historical_recall_total": len(hist_items),
                "restart_category_pass": sum(1 for a in restart_items if a["answer_score"]["status"] == "PASS"),
                "restart_category_total": len(restart_items),
                "latency_ms": {
                    "mean": round(statistics.mean(lats), 2) if lats else None,
                    "median": round(statistics.median(lats), 2) if lats else None,
                    "p95": round(lats[min(len(lats) - 1, int(0.95 * len(lats)))], 2) if lats else None,
                    "max": round(max(lats), 2) if lats else None,
                },
                "by_category": cat_acc,
            }

        # Paired comparison B - A over matched probe_ids
        paired_probes = [
            p["probe_id"]
            for p in fixtures["probes"]
            if (p["probe_id"], CONDITIONS[0]) in ans_map and (p["probe_id"], CONDITIONS[1]) in ans_map
        ]
        pairs = [
            (
                1 if ans_map[(pid, CONDITIONS[0])]["answer_score"]["status"] == "PASS" else 0,
                1 if ans_map[(pid, CONDITIONS[1])]["answer_score"]["status"] == "PASS" else 0,
            )
            for pid in paired_probes
        ]
        both_pass = sum(1 for a, b in pairs if a == 1 and b == 1)
        a_only = sum(1 for a, b in pairs if a == 1 and b == 0)
        b_only = sum(1 for a, b in pairs if a == 0 and b == 1)
        both_fail = sum(1 for a, b in pairs if a == 0 and b == 0)
        diff_b_minus_a = round((b_only - a_only) / len(pairs), 4) if pairs else 0.0

        cohorts_summary[model_name] = {
            "status": status,
            "observed": len(ans_map),
            "planned": planned_obs,
            "per_condition": per_cond,
            "paired_comparison_B_minus_A": {
                "paired_n": len(pairs),
                "both_pass": both_pass,
                "A_only_pass": a_only,
                "B_only_pass": b_only,
                "both_fail": both_fail,
                "accuracy_diff_B_minus_A": diff_b_minus_a,
                "bootstrap_95ci": _paired_diff_bootstrap_ci(pairs),
                "mcnemar_exact_p": _mcnemar_exact_p(a_only, b_only),
            },
        }

    overall_complete = (
        actual_obs == planned_obs
        and all(cohorts_summary[m].get("status") == "COMPLETE" for m in MODEL_CONFIGS)
    )
    summary = {
        "experiment": "PAM-001",
        "run_id": run_dir.name,
        "overall_status": "COMPLETE" if overall_complete else f"INCOMPLETE (offline={actual_obs}/{planned_obs})",
        "planned_probes": planned_probes,
        "planned_observations_per_cohort": planned_obs,
        "executed_offline_observations": actual_obs,
        "negative_controls_all_passed": all(c["control_passed"] for c in neg_controls["controls"]),
        "offline_stages_by_condition": offline_by_condition,
        "answer_cohorts": cohorts_summary,
        "drift_representation_gaps": DRIFT_REPRESENTATION_GAPS,
    }
    _fsync_json(run_dir / "summary.json", summary)

    # Generate SHA-256 manifest of all evidence files (excluding SHA256SUMS itself)
    manifest_lines = []
    for path in sorted(run_dir.rglob("*")):
        if path.is_file() and path.name != "SHA256SUMS":
            rel = path.relative_to(run_dir)
            manifest_lines.append(f"{_sha256_file(path)}  {rel}")
    (run_dir / "SHA256SUMS").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")
    print(f"[FINALIZE] Wrote summary.json and SHA256SUMS ({len(manifest_lines)} files)", flush=True)


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(description="PHI//DRIFT PAM-001 Experiment Runner")
    parser.add_argument("--worker", choices=("write", "read"), default=None)
    parser.add_argument("--condition", choices=CONDITIONS, default=None)
    parser.add_argument("--sandbox-dir", type=Path, default=None)
    parser.add_argument("--payload-json", type=str, default=None)

    parser.add_argument("--phase", choices=("canary", "capture", "answer", "finalize"), default=None)
    parser.add_argument("--run-dir", type=Path, default=None)
    parser.add_argument("--model", choices=tuple(MODEL_CONFIGS.keys()), default=None)
    args = parser.parse_args()

    if args.worker == "write":
        assert args.condition and args.sandbox_dir and args.payload_json
        _worker_write(args.condition, args.sandbox_dir, json.loads(args.payload_json))
        return
    if args.worker == "read":
        assert args.condition and args.sandbox_dir and args.payload_json
        _worker_read(args.condition, args.sandbox_dir, json.loads(args.payload_json))
        return

    if not args.phase:
        parser.error("Specify --phase (canary, capture, answer, finalize)")

    run_dir = args.run_dir
    if run_dir is None:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        run_dir = REPO_ROOT / "results" / "pam001" / f"pam001_{ts}"
    run_dir.mkdir(parents=True, exist_ok=True)

    # Freeze fixtures, answer_key, and protocol BEFORE execution (never overwrite if already frozen)
    fixtures_path = run_dir / "fixtures.json"
    key_path = run_dir / "answer_key.json"
    protocol_path = run_dir / "protocol.json"

    if not fixtures_path.exists() or not key_path.exists():
        fixtures, answer_key = build_frozen_dataset()
        _fsync_json(fixtures_path, fixtures)
        _fsync_json(key_path, answer_key)
    else:
        fixtures = json.loads(fixtures_path.read_text(encoding="utf-8"))
        answer_key = json.loads(key_path.read_text(encoding="utf-8"))

    if not protocol_path.exists():
        preflight = collect_preflight()
        protocol = {
            "experiment": "PAM-001",
            "frozen_at_utc": datetime.now(timezone.utc).isoformat(),
            "conditions": {
                "A_flat_persistent": "Flat SQLite persistent store + LocalEmbeddingFunction cosine top-k (no revision resolution, no DMU, no conflict banner, no visibility filter)",
                "B_drift_structured": "Unmodified DRIFT DriftMemory (SQLite+Chroma + LocalEmbeddingFunction + resolve_active_revisions + DMU + detect_revision_conflicts) + CognitiveOrchestrator.assemble_prompt",
            },
            "shared_parameters": {
                "memory_k": MEMORY_K,
                "memory_char_budget": MEMORY_CHAR_BUDGET,
                "system_prompt": SYSTEM_PROMPT,
                "model_configs": MODEL_CONFIGS,
                "response_caching_disabled": True,
                "cloud_fallback_disabled": True,
            },
            "fixtures_sha256": _sha256_file(fixtures_path),
            "answer_key_sha256": _sha256_file(key_path),
            "preflight": preflight,
            "drift_representation_gaps": DRIFT_REPRESENTATION_GAPS,
        }
        _fsync_json(protocol_path, protocol)

    if args.phase == "canary":
        print(f"[CANARY] run_dir={run_dir}", flush=True)
        canary_ids = set(fixtures["canary_probe_ids"])
        for probe in fixtures["probes"]:
            if probe["probe_id"] not in canary_ids:
                continue
            for cond in CONDITIONS:
                run_probe_capture(run_dir, probe, cond, answer_key[probe["probe_id"]])
        run_negative_controls(run_dir, answer_key)
        return

    if args.phase == "capture":
        print(f"[CAPTURE] run_dir={run_dir} (30 probes x 2 conditions = 60 observations)", flush=True)
        for probe in fixtures["probes"]:
            for cond in CONDITIONS:
                obs_file = run_dir / "observations" / f"{probe['probe_id']}__{cond}.json"
                if obs_file.exists():
                    continue
                run_probe_capture(run_dir, probe, cond, answer_key[probe["probe_id"]])
        run_negative_controls(run_dir, answer_key)
        return

    if args.phase == "answer":
        if not args.model:
            parser.error("--phase answer requires --model")
        run_answer_cohort(run_dir, args.model)
        return

    if args.phase == "finalize":
        finalize_run(run_dir)
        return


if __name__ == "__main__":
    main()
