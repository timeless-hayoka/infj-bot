"""Security and production-path tests for the read-only DRIFT cloud adapter."""

import pytest
from drift.core.cloud_adapter import create_app
from fastapi.testclient import TestClient


def test_missing_token_configuration_fails_closed(monkeypatch):
    monkeypatch.delenv("DRIFT_PLUGIN_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="DRIFT_PLUGIN_TOKEN"):
        create_app()


def test_health_requires_authentication(monkeypatch):
    monkeypatch.setenv("DRIFT_PLUGIN_TOKEN", "test-secret-long-enough")
    client = TestClient(create_app())
    assert client.get("/health").status_code == 401
    assert (
        client.get("/health", headers={"Authorization": "Bearer wrong"}).status_code
        == 401
    )
    response = client.get(
        "/health", headers={"Authorization": "Bearer test-secret-long-enough"}
    )
    assert response.status_code == 200
    assert response.json()["status"] == "ready"


def test_memory_search_reaches_real_production_function(monkeypatch):
    monkeypatch.setenv("DRIFT_PLUGIN_TOKEN", "test-secret-long-enough")
    from drift.core import mcp_server

    observed = []

    def production_search(query, n_results=5):
        observed.append((query, n_results))
        return "[memory]\nVerified result"

    monkeypatch.setattr(mcp_server, "memory_search", production_search)
    client = TestClient(create_app())
    headers = {"Authorization": "Bearer test-secret-long-enough"}
    response = client.post(
        "/memory/search", json={"query": "recovery", "limit": 3}, headers=headers
    )
    assert response.status_code == 200
    assert response.json() == {"result": "[memory]\nVerified result"}
    assert observed == [("recovery", 3)]


def test_memory_search_rejects_invalid_input_and_unauthorized_calls(monkeypatch):
    monkeypatch.setenv("DRIFT_PLUGIN_TOKEN", "test-secret-long-enough")
    client = TestClient(create_app())
    assert client.post("/memory/search", json={"query": "private"}).status_code == 401
    headers = {"Authorization": "Bearer test-secret-long-enough"}
    assert (
        client.post(
            "/memory/search", json={"query": "", "limit": 2}, headers=headers
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/memory/search", json={"query": "x", "limit": 100}, headers=headers
        ).status_code
        == 422
    )


def test_persisted_memory_survives_restart_through_http(tmp_path, monkeypatch):
    """Exercise real persistent storage through the production MCP search path."""
    from drift.core.memory import DriftMemory

    from drift.core import embeddings, mcp_server

    # Exercise real storage and retrieval with deterministic offline embeddings.
    monkeypatch.setattr(
        embeddings, "_global_embedding_function", embeddings.LocalEmbeddingFunction()
    )
    monkeypatch.setenv("DRIFT_PLUGIN_TOKEN", "test-secret-long-enough")
    original_memory = mcp_server.memory
    try:
        first = DriftMemory(
            persist_directory=str(tmp_path / "isolated_memory"), use_semantic=False
        )
        first.save_interaction_sync(
            "persistent recovery marker cobalt-heron-427",
            "The recovery evidence is stored.",
        )
        mcp_server.memory = None
        reopened = DriftMemory(
            persist_directory=str(tmp_path / "isolated_memory"), use_semantic=False
        )
        mcp_server.memory = reopened
        client = TestClient(create_app())
        response = client.post(
            "/memory/search",
            json={"query": "persistent recovery marker cobalt-heron-427", "limit": 5},
            headers={"Authorization": "Bearer test-secret-long-enough"},
        )
        assert response.status_code == 200, response.text
        assert "cobalt-heron-427" in response.json()["result"]
    finally:
        mcp_server.memory = original_memory


@pytest.mark.asyncio
async def test_project_search_requires_its_own_token_and_returns_only_its_store(
    tmp_path, monkeypatch
):
    import json

    from drift.core.memory import DriftMemory
    from httpx import ASGITransport, AsyncClient

    from drift.core import embeddings

    monkeypatch.setattr(
        embeddings, "_global_embedding_function", embeddings.LocalEmbeddingFunction()
    )
    monkeypatch.setenv("DRIFT_PLUGIN_TOKEN", "operator-test-token")
    token_by_project = {
        "alpha": "alpha-project-test-token",
        "beta": "beta-project-test-token",
    }
    config = {}
    for project, project_token in token_by_project.items():
        directory = tmp_path / project
        token_env = f"TEST_PROJECT_{project.upper()}"
        monkeypatch.setenv(token_env, project_token)
        config[project] = {"directory": str(directory), "token_env": token_env}
        memory = DriftMemory(persist_directory=str(directory), use_semantic=False)
        memory.save_interaction_sync(f"release marker {project}", "Stored evidence.")
        if project == "alpha":
            from datetime import datetime

            from drift.core.unified_memory import Event

            memory.unified_manager.remember_sync(
                Event(
                    type="interaction",
                    content="release marker retired-alpha",
                    timestamp=datetime.now(),
                ),
                {"superseded": True},
            )
    monkeypatch.setenv("DRIFT_PROJECT_MEMORY", json.dumps(config))

    def headers(token):
        return {"Authorization": f"Bearer {token}"}

    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://test"
    ) as client:
        query = {"query": "release marker", "limit": 3}
        for path, token in (
            ("/projects/beta/memory/search", token_by_project["alpha"]),
            ("/projects/alpha/memory/search", token_by_project["beta"]),
            ("/projects/alpha/memory/search", "operator-test-token"),
            ("/projects/missing/memory/search", token_by_project["alpha"]),
            ("/memory/search", token_by_project["alpha"]),
        ):
            rejected = await client.post(path, json=query, headers=headers(token))
            assert rejected.status_code == 401

        for project, token in token_by_project.items():
            response = await client.post(
                f"/projects/{project}/memory/search", json=query, headers=headers(token)
            )
            assert response.status_code == 200, response.text
            assert [record["content"] for record in response.json()["records"]] == [
                f"user: release marker {project}\nBot: Stored evidence."
            ]


def test_project_configuration_rejects_aliases_and_shared_credentials(
    tmp_path, monkeypatch
):
    import json

    monkeypatch.setenv("DRIFT_PLUGIN_TOKEN", "operator-test-token")
    monkeypatch.setenv("TEST_ALPHA_TOKEN", "alpha-project-test-token")
    monkeypatch.setenv("TEST_BETA_TOKEN", "beta-project-test-token")
    for filename in ("unified_memory.db", "chroma.sqlite3"):
        (tmp_path / filename).touch()
    config = {
        "alpha": {"directory": str(tmp_path), "token_env": "TEST_ALPHA_TOKEN"},
        "beta": {"directory": str(tmp_path), "token_env": "TEST_BETA_TOKEN"},
    }
    monkeypatch.setenv("DRIFT_PROJECT_MEMORY", json.dumps(config))
    with pytest.raises(ValueError, match="distinct store"):
        create_app()
    config.pop("beta")
    config["alpha"]["token_env"] = "DRIFT_PLUGIN_TOKEN"
    monkeypatch.setenv("DRIFT_PROJECT_MEMORY", json.dumps(config))
    with pytest.raises(ValueError, match="distinct bearer"):
        create_app()
