from types import SimpleNamespace

import pytest

from adapters.memory_adapter import MemoryAdapter


def test_three_layers():
    entry = SimpleNamespace(
        unified_id="1",
        event=SimpleNamespace(content="alpha"),
        metadata={"source": "test"},
        score=0.9,
    )
    manager = SimpleNamespace(recall_sync=lambda query, limit: [entry])
    adapter = MemoryAdapter(
        working=SimpleNamespace(working_memory=["alpha thought", "unrelated"]),
        semantic=manager,
        shared_search=lambda query, limit: [{"content": "alpha shared"}],
    )
    result = adapter.query_all("alpha")
    assert result["working"]["records"] == ["alpha thought"]
    assert result["semantic"]["records"][0]["id"] == "1"
    assert result["shared"]["records"] == [{"content": "alpha shared"}]


def test_unbound_layers_are_not_empty_success():
    result = MemoryAdapter().query_all("alpha")
    assert all(layer["status"] == "unavailable" for layer in result.values())


def test_backend_failure_is_explicit():
    def broken(query, limit):
        raise RuntimeError("private detail")

    result = MemoryAdapter(shared_search=broken).query_all("alpha")
    assert result["shared"] == {"status": "error", "records": []}


def test_blank_query_rejected():
    with pytest.raises(ValueError):
        MemoryAdapter().query_all(" ")


def test_retired_semantic_record_withheld():
    entry = SimpleNamespace(
        unified_id="old",
        event=SimpleNamespace(content="old"),
        metadata={"superseded": True},
        score=1,
    )
    manager = SimpleNamespace(recall_sync=lambda query, limit: [entry])
    result = MemoryAdapter(semantic=manager).query_all("old")
    assert result["semantic"]["records"] == []
