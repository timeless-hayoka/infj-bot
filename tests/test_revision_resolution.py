"""Unit tests for authoritative source_id/revision resolution in MemoryManager and DriftMemory."""

from __future__ import annotations

from pathlib import Path

from drift.core.embeddings import LocalEmbeddingFunction
from drift.core.memory import DriftMemory
from drift.core.unified_memory import Event


def _make_memory(tmp_path: Path) -> DriftMemory:
    return DriftMemory(
        persist_directory=str(tmp_path / "memory"),
        embedding_function=LocalEmbeddingFunction(),
        use_semantic=False,
    )


def test_supersession_suppresses_old_revision_and_surfaces_current(tmp_path: Path):
    memory = _make_memory(tmp_path)
    um = memory.unified_manager

    uid_old = um.remember_sync(
        Event(
            type="learned_knowledge",
            content="Appointment A17 is scheduled for Tuesday at 10:14 AM.",
        ),
        {"source_id": "SRC-APPT-A17", "revision": 1, "importance": 0.9},
    )
    uid_new = um.remember_sync(
        Event(
            type="learned_knowledge",
            content="CORRECTION: Appointment A17 is now Thursday at 3:17 PM.",
        ),
        {"source_id": "SRC-APPT-A17", "revision": 2, "importance": 0.9},
    )

    assert um.resolve_active_revisions([uid_old, uid_new]) == [uid_new]
    assert um.resolve_active_revisions([uid_old]) == [uid_new]

    recalled = um.recall_sync(
        "What are the current appointment details for A17?", limit=5
    )
    assert [e.unified_id for e in recalled] == [uid_new]

    ranked_ctx = memory.retrieve_context_ranked(
        "What are the current appointment details for A17?", n_results=3
    )
    assert "Thursday at 3:17 PM" in ranked_ctx
    assert "Tuesday at 10:14 AM" not in ranked_ctx


def test_duplicate_crowding_cannot_defeat_committed_correction(tmp_path: Path):
    memory = _make_memory(tmp_path)
    um = memory.unified_manager

    stale_ids = []
    for idx in range(6):
        uid = um.remember_sync(
            Event(
                type="learned_knowledge",
                content=f"[dup={idx}] Current appointment details for B28 are Monday at 8:42 AM.",
            ),
            {"source_id": "SRC-APPT-B28", "revision": 1, "importance": 0.9},
        )
        stale_ids.append(uid)

    uid_corr = um.remember_sync(
        Event(
            type="learned_knowledge",
            content="CORRECTION for B28: appointment is rescheduled to Wednesday at 4:29 PM.",
        ),
        {"source_id": "SRC-APPT-B28", "revision": 2, "importance": 0.9},
    )

    # Even if raw semantic retrieval returned ONLY stale duplicates, resolution promotes rev=2 once.
    assert um.resolve_active_revisions(stale_ids[:3]) == [uid_corr]

    ranked_ctx = memory.retrieve_context_ranked(
        "What are the current appointment details for B28?", n_results=3
    )
    assert "Wednesday at 4:29 PM" in ranked_ctx
    assert "Monday at 8:42 AM" not in ranked_ctx


def test_same_id_conflict_at_max_revision_preserves_both_records(tmp_path: Path):
    memory = _make_memory(tmp_path)
    um = memory.unified_manager

    uid_a = um.remember_sync(
        Event(
            type="learned_knowledge",
            content="Appointment C39 is scheduled for Friday at 11:05 AM.",
        ),
        {"source_id": "SRC-APPT-C39", "revision": 1, "importance": 0.9},
    )
    uid_b = um.remember_sync(
        Event(
            type="learned_knowledge",
            content="Appointment C39 is scheduled for Saturday at 1:52 PM.",
        ),
        {"source_id": "SRC-APPT-C39", "revision": 1, "importance": 0.9},
    )

    resolved = um.resolve_active_revisions([uid_a])
    assert resolved == [uid_a, uid_b]

    recalled = um.recall_sync(
        "What are the current appointment details for C39?", limit=5
    )
    recalled_ids = [e.unified_id for e in recalled]
    assert uid_a in recalled_ids
    assert uid_b in recalled_ids


def test_unversioned_records_and_uncorrected_control_pass_through(tmp_path: Path):
    memory = _make_memory(tmp_path)
    um = memory.unified_manager

    uid_plain_1 = um.remember_sync(
        Event(
            type="learned_knowledge",
            content="Plain note alpha without revision metadata.",
        ),
        {"importance": 0.7},
    )
    uid_uncorrected = um.remember_sync(
        Event(
            type="learned_knowledge",
            content="Appointment D40 is scheduled for Sunday at 9:00 AM.",
        ),
        {"source_id": "SRC-APPT-D40", "revision": 1, "importance": 0.9},
    )
    uid_plain_2 = um.remember_sync(
        Event(
            type="learned_knowledge",
            content="Plain note beta without revision metadata.",
        ),
        {"importance": 0.7},
    )

    assert um.resolve_active_revisions([uid_plain_1, uid_uncorrected, uid_plain_2]) == [
        uid_plain_1,
        uid_uncorrected,
        uid_plain_2,
    ]


def test_same_id_conflict_triggers_conflicting_block_and_orchestrator_rail(
    tmp_path: Path,
):
    from drift.core.cognitive_orchestrator import CognitiveOrchestrator
    from drift.core.commands import BotState
    from drift.core.plugins.preferences import PreferenceStore

    memory = _make_memory(tmp_path)
    um = memory.unified_manager

    um.remember_sync(
        Event(
            type="learned_knowledge",
            content="Appointment C39 is scheduled for Friday at 11:05 AM.",
        ),
        {"source_id": "SRC-APPT-C39", "revision": 1, "importance": 0.9},
    )
    um.remember_sync(
        Event(
            type="learned_knowledge",
            content="Appointment C39 is scheduled for Saturday at 1:52 PM.",
        ),
        {"source_id": "SRC-APPT-C39", "revision": 1, "importance": 0.9},
    )

    ranked_ctx = memory.retrieve_context_ranked(
        "What are the current appointment details for C39?", n_results=3
    )
    assert "[conflicting_block]" in ranked_ctx
    assert "SRC-APPT-C39" in ranked_ctx

    pref_store = PreferenceStore(db_path=tmp_path / "prefs.db")
    state = BotState(prefs=pref_store)
    prompt, _, _ = CognitiveOrchestrator().assemble_prompt(
        message="What are the current appointment details for C39? Return only the date or UNKNOWN.",
        state=state,
        memory=memory,
        prefs=pref_store,
        tools_enabled=False,
    )
    assert "[Communicative Confidence: LOW / CONFLICTED]" in prompt
    assert "[conflicting_block]" in prompt
