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


def test_live_callers_forward_perspective_filters(tmp_path: Path, monkeypatch) -> None:
    from drift.core import mcp_server
    from drift.core.commands import BotState
    from drift.core.plugins.preferences import PreferenceStore
    from drift.core.prompt_builder import build_chat_prompt

    mem = _make_memory(tmp_path)
    mem.unified_manager.remember_sync(
        Event(type="patient_belief", content="Sam originally believed follow-up was Monday."),
        {
            "record_id": "LIVE-1",
            "subject": "PAT-SAM",
            "source_id": "PAT-SAM:followup:belief",
            "revision": 1,
            "visibility_scope": "patient_visible",
            "importance": 0.9,
        },
    )
    mem.unified_manager.remember_sync(
        Event(type="patient_belief", content="Sam now believes follow-up is Thursday."),
        {
            "record_id": "LIVE-2",
            "subject": "PAT-SAM",
            "source_id": "PAT-SAM:followup:belief",
            "revision": 2,
            "visibility_scope": "patient_visible",
            "importance": 0.9,
        },
    )
    mem.unified_manager.remember_sync(
        Event(type="objective_chart", content="Secret chart note: billing code ZETA-9."),
        {
            "record_id": "LIVE-CHART",
            "subject": "PAT-SAM",
            "source_id": "PAT-SAM:billing:chart",
            "revision": 1,
            "visibility_scope": "chart_only",
            "importance": 0.9,
        },
    )

    # 1. DriftMemory.search()
    hits = mem.search(
        "Sam follow-up billing",
        n_results=5,
        visibility_scope="patient_visible",
        subject="PAT-SAM",
        revision_mode="historical",
    )
    assert len(hits) == 1
    assert "Monday" in hits[0][0]
    assert "ZETA-9" not in hits[0][0]

    # 2. build_chat_prompt()
    prefs = PreferenceStore(db_path=tmp_path / "prefs.db")
    state = BotState(prefs=prefs)
    prompt, _, _ = build_chat_prompt(
        "What is Sam's follow-up?",
        state=state,
        memory=mem,
        prefs=prefs,
        tools_enabled=False,
        visibility_scope="patient_visible",
        subject="PAT-SAM",
        revision_mode="active",
    )
    assert "Thursday" in prompt
    assert "ZETA-9" not in prompt

    # 3. MCP memory_search()
    monkeypatch.setattr(mcp_server, "get_memory", lambda: mem)
    out = mcp_server.memory_search(
        "Sam follow-up billing",
        n_results=5,
        visibility_scope="patient_visible",
        subject="PAT-SAM",
        revision_mode="historical",
    )
    assert "Monday" in out
    assert "ZETA-9" not in out


def test_http_api_chat_forwards_perspective_fields_and_validates_mode(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from interfaces import api as api_mod

    captured: dict = {}

    def fake_build_chat_prompt(message, *args, **kwargs):
        captured["message"] = message
        captured["visibility_scope"] = kwargs.get("visibility_scope")
        captured["subject"] = kwargs.get("subject")
        captured["revision_mode"] = kwargs.get("revision_mode")
        return "PROMPT_OK", {"label": "neutral", "intensity": 0.0}, {"score": 0.0}

    import threading

    class FakeBrain:
        _request_budget_local = threading.local()

        def agent_turn(self, prompt, **kwargs):
            return "ANSWER_OK"

        def evaluate_last(self, prompt, output):
            return None

    class FakeMemory:
        def save_interaction(self, *args, **kwargs):
            return None

    monkeypatch.setattr(api_mod, "build_chat_prompt", fake_build_chat_prompt)
    monkeypatch.setattr(api_mod, "_get_brain", lambda: FakeBrain())
    monkeypatch.setattr(api_mod, "_get_memory", lambda: FakeMemory())
    monkeypatch.setattr(api_mod, "_get_doc_store", lambda: None)

    client = TestClient(api_mod.app)

    bad = client.post(
        "/api/chat",
        json={"message": "hi", "revision_mode": "invalid_mode"},
    )
    assert bad.status_code == 400

    ok = client.post(
        "/api/chat",
        json={
            "message": "What did Sam originally believe?",
            "visibility_scope": "patient_visible",
            "subject": "PAT-SAM",
            "revision_mode": "historical",
        },
    )
    assert ok.status_code == 200
    assert captured == {
        "message": "What did Sam originally believe?",
        "visibility_scope": "patient_visible",
        "subject": "PAT-SAM",
        "revision_mode": "historical",
    }


def test_prune_sync_never_resurrects_high_emotion_superseded_revision(tmp_path: Path) -> None:
    from datetime import timedelta

    mem = _make_memory(tmp_path)
    t0 = datetime(2026, 10, 1, 9, 0)
    mem.unified_manager.remember_sync(
        Event(type="learned_knowledge", content="Orders API endpoint is /v1/orders.", timestamp=t0),
        {
            "record_id": "REV1",
            "source_id": "api:orders",
            "revision": 1,
            "importance": 0.6,
            "emotion_intensity": 0.95,
        },
    )
    mem.unified_manager.remember_sync(
        Event(type="learned_knowledge", content="Orders API endpoint is /v2/orders.", timestamp=t0 + timedelta(days=1)),
        {
            "record_id": "REV2",
            "source_id": "api:orders",
            "revision": 2,
            "importance": 0.5,
            "emotion_intensity": 0.20,
        },
    )

    stats = mem.unified_manager.prune_sync(
        now=t0 + timedelta(days=60), threshold=0.20, max_memories=1, force=True
    )
    assert stats.sqlite_deleted == 1
    recalled = mem.unified_manager.recall_sync("What is the Orders API endpoint?", limit=5)
    assert len(recalled) == 1
    assert recalled[0].metadata["record_id"] == "REV2"
    assert "/v2/orders" in recalled[0].event.content


def test_dmu_diversity_floor_backfills_single_category_pool() -> None:
    from drift.core.dmu import ScoredMemory, apply_diversity_floor

    scored = [
        ScoredMemory(
            memory={"id": f"m{i}"},
            base_similarity=0.9 - i * 0.1,
            dmu_score=0.9 - i * 0.1,
            decay_component=1.0,
            reinforcement=0.5,
            salience=0.5,
            category="patient_belief",
        )
        for i in range(4)
    ]
    selected = apply_diversity_floor(scored, max_fraction=0.40, top_k=3)
    assert [m.memory["id"] for m in selected] == ["m0", "m1", "m2"]


def test_historical_revision_mode_returns_single_revision_when_unsuperseded(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    mem.unified_manager.remember_sync(
        Event(type="patient_event", content="Rowan was originally told Monday and believed Monday."),
        {
            "record_id": "ROWAN-EV1",
            "event_id": 1,
            "subject": "Rowan",
            "source_id": "Rowan:schedule:event",
            "revision": 1,
            "visibility_scope": "patient_visible",
            "importance": 0.9,
        },
    )
    mem.unified_manager.remember_sync(
        Event(type="objective_chart", content="Chart updated to Thursday."),
        {
            "record_id": "ROWAN-EV2",
            "event_id": 2,
            "subject": "Rowan",
            "source_id": "Rowan:schedule:chart",
            "revision": 2,
            "visibility_scope": "chart_only",
            "importance": 0.9,
        },
    )
    recalled = mem.unified_manager.recall_sync(
        "What day were you originally told?",
        limit=3,
        visibility_scope="patient_visible",
        subject="Rowan",
        revision_mode="historical",
    )
    assert [e.metadata["record_id"] for e in recalled] == ["ROWAN-EV1"]




