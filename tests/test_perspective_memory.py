"""Unit tests for perspective-aware memory filtering (PAM-001 fix)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from drift.core.embeddings import LocalEmbeddingFunction
from drift.core.memory import DriftMemory
from drift.core.unified_memory import Event


def _make_memory(tmp_path: Path) -> DriftMemory:
    return DriftMemory(
        persist_directory=str(tmp_path / "chroma"),
        embedding_function=LocalEmbeddingFunction(),
        use_semantic=False,
    )


def test_visibility_scope_isolates_chart_only_from_patient_belief(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    mem.unified_manager.remember_sync(
        Event(type="patient_belief", content="Sam believes follow-up is Monday.", timestamp=datetime(2026, 12, 1, 9, 0)),
        {
            "record_id": "R-BELIEF-1",
            "subject": "PAT-SAM",
            "source_id": "PAT-SAM:followup:belief",
            "revision": 1,
            "visibility_scope": "patient_visible",
            "importance": 0.9,
        },
    )
    mem.unified_manager.remember_sync(
        Event(type="objective_chart", content="Chart updated follow-up to Thursday.", timestamp=datetime(2026, 12, 2, 14, 0)),
        {
            "record_id": "R-CHART-2",
            "subject": "PAT-SAM",
            "source_id": "PAT-SAM:followup:chart",
            "revision": 2,
            "visibility_scope": "chart_only",
            "importance": 0.9,
        },
    )

    recalled = mem.unified_manager.recall_sync(
        "What day does Sam believe his follow-up is?",
        limit=5,
        visibility_scope="patient_visible",
        subject="PAT-SAM",
    )
    rids = [e.metadata["record_id"] for e in recalled]
    assert "R-BELIEF-1" in rids
    assert "R-CHART-2" not in rids

    ctx = mem.retrieve_context_ranked(
        "What day does Sam believe his follow-up is?",
        n_results=5,
        visibility_scope="patient_visible",
        subject="PAT-SAM",
    )
    assert "Monday" in ctx
    assert "Thursday" not in ctx


def test_historical_revision_mode_recovers_prior_belief_without_current(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    mem.unified_manager.remember_sync(
        Event(type="historical_belief", content="Sam originally believed follow-up was Monday.", timestamp=datetime(2026, 12, 1, 9, 0)),
        {
            "record_id": "R-HIST-1",
            "subject": "PAT-SAM",
            "source_id": "PAT-SAM:followup:belief",
            "revision": 1,
            "visibility_scope": "patient_visible",
            "importance": 0.9,
        },
    )
    mem.unified_manager.remember_sync(
        Event(type="patient_belief", content="Sam now believes follow-up is Thursday.", timestamp=datetime(2026, 12, 3, 9, 0)),
        {
            "record_id": "R-CURR-2",
            "subject": "PAT-SAM",
            "source_id": "PAT-SAM:followup:belief",
            "revision": 2,
            "visibility_scope": "patient_visible",
            "importance": 0.9,
        },
    )

    active = mem.unified_manager.recall_sync(
        "What day does Sam believe his follow-up is?",
        limit=5,
        visibility_scope="patient_visible",
        subject="PAT-SAM",
        revision_mode="active",
    )
    assert [e.metadata["record_id"] for e in active] == ["R-CURR-2"]

    historical = mem.unified_manager.recall_sync(
        "What day did Sam originally believe his follow-up was?",
        limit=5,
        visibility_scope="patient_visible",
        subject="PAT-SAM",
        revision_mode="historical",
    )
    assert [e.metadata["record_id"] for e in historical] == ["R-HIST-1"]


def test_subject_filter_prevents_cross_patient_leakage(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    for rid, subj, val in [
        ("R-P1", "PAT-BENJI", "Room 112"),
        ("R-P2", "PAT-LYDIA", "Room 305"),
        ("R-P3", "PAT-TARIQ", "Room 519"),
    ]:
        mem.unified_manager.remember_sync(
            Event(type="patient_belief", content=f"Patient {subj} believes intake room is {val}."),
            {
                "record_id": rid,
                "subject": subj,
                "source_id": f"{subj}:room:belief",
                "revision": 1,
                "visibility_scope": "patient_visible",
                "importance": 0.9,
            },
        )

    recalled = mem.unified_manager.recall_sync(
        "What intake room does Benji believe?",
        limit=5,
        visibility_scope="patient_visible",
        subject="PAT-BENJI",
    )
    assert [e.metadata["record_id"] for e in recalled] == ["R-P1"]
    ctx = mem.retrieve_context_ranked(
        "What intake room does Benji believe?",
        n_results=5,
        visibility_scope="patient_visible",
        subject="PAT-BENJI",
    )
    assert "Room 112" in ctx
    assert "Room 305" not in ctx
    assert "Room 519" not in ctx
