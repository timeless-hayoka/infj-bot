"""Regression test for duplicate memory delivery."""

from drift.core.causal_wiring import retrieved_memory_keys_var
from drift.core.dmu import DMURetriever
from drift.core.memory import DriftMemory


def test_duplicate_ranked_ids(tmp_path, monkeypatch):
    memory = DriftMemory(
        persist_directory=str(tmp_path)
    )

    memory.save_interaction_sync(
        "synthetic identifier",
        "RESEARCH-4827",
    )

    records = memory.unified_manager.get_recent_sync(
        "interaction"
    )

    assert len(records) == 1
    key = records[0].unified_id

    monkeypatch.setattr(
        DMURetriever,
        "retrieve",
        lambda *_a, **_kw: [
            {"id": key, "document": "obsolete text"},
            {"id": key, "document": "obsolete text"},
        ],
    )

    context = memory.retrieve_context_ranked(
        "research identifier"
    )

    assert context.count("RESEARCH-4827") == 1
    assert "obsolete text" not in context
    assert retrieved_memory_keys_var.get() == [key]
