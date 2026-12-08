"""Small authenticated, read-only HTTP adapter for the existing DRIFT runtime.

This is an internal HTTP adapter, not a public MCP protocol endpoint.
Expose it only behind HTTPS with additional network-level protections.
"""

import json
import os
import re
import secrets
from functools import partial
from pathlib import Path
from threading import Lock

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from drift.adapters.memory_adapter import MemoryAdapter


class MemoryQuery(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=5, ge=1, le=10)


def _project_memory_config(operator_token: str) -> dict[str, tuple[str, Path]]:
    """Bind project IDs to distinct bearer tokens and provisioned stores."""
    config = json.loads(os.environ.get("DRIFT_PROJECT_MEMORY", "{}"))
    if not isinstance(config, dict):
        raise TypeError("DRIFT_PROJECT_MEMORY must be a JSON object")

    projects = {}
    tokens = {operator_token}
    stores = set()
    database_ids = set()
    for project, definition in config.items():
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", project) or not isinstance(
            definition, dict
        ):
            raise ValueError("Invalid DRIFT_PROJECT_MEMORY project definition")
        token_env, directory = definition.get("token_env"), definition.get("directory")
        if not isinstance(token_env, str) or not isinstance(directory, str):
            raise TypeError("A project needs token_env and directory")
        token = os.environ.get(token_env, "")
        store = Path(directory).expanduser().resolve()
        if len(token) < 16 or not token.isascii() or token in tokens:
            raise ValueError("Each project needs a distinct bearer token")
        if not Path(directory).expanduser().is_absolute() or store in stores:
            raise ValueError("Each project needs an absolute, distinct store directory")
        for filename in ("unified_memory.db", "chroma.sqlite3"):
            database = store / filename
            if database.is_symlink() or not database.is_file():
                raise ValueError(
                    "Project memory must use provisioned, local database files"
                )
            info = database.stat()
            identity = (info.st_dev, info.st_ino)
            if identity in database_ids:
                raise ValueError("Project memory database files must be distinct")
            database_ids.add(identity)
        projects[project] = token, store
        tokens.add(token)
        stores.add(store)
    return projects


def create_app() -> FastAPI:
    token = os.environ.get("DRIFT_PLUGIN_TOKEN", "")
    if len(token) < 16:
        raise RuntimeError(
            "DRIFT_PLUGIN_TOKEN must be configured with at least 16 characters"
        )

    app = FastAPI(
        title="DRIFT Read-Only Cloud Adapter",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    async def authenticate(authorization: str | None = Header(default=None)) -> None:
        supplied = ""
        if authorization and authorization.startswith("Bearer "):
            supplied = authorization[7:]
        if not secrets.compare_digest(supplied, token):
            raise HTTPException(status_code=401, detail="Unauthorized")

    projects = _project_memory_config(token)
    backends = {}
    backend_lock = Lock()

    @app.post("/projects/{project}/memory/search")
    def search_project_memory(
        project: str,
        body: MemoryQuery,
        authorization: str | None = Header(default=None),
    ) -> dict:
        supplied = (
            authorization[7:]
            if authorization and authorization.startswith("Bearer ")
            else ""
        )
        target = projects.get(project)
        if (
            not supplied.isascii()
            or target is None
            or not secrets.compare_digest(supplied, target[0])
        ):
            raise HTTPException(status_code=401, detail="Unauthorized")
        try:
            from drift.core.config import PERSIST_DIRECTORY
            from drift.core.memory import DriftMemory

            store = target[1]
            if store == Path(PERSIST_DIRECTORY).resolve():
                raise RuntimeError(
                    "The operator store cannot be used as a project store"
                )
            with backend_lock:
                if project not in backends:
                    memory = DriftMemory(persist_directory=str(store))

                    backends[project] = MemoryAdapter(
                        shared_search=partial(MemoryAdapter.search_records, memory)
                    )
                adapter = backends[project]
            layer = adapter.query_all(body.query, body.limit)["shared"]
            if layer["status"] != "ok":
                raise RuntimeError("Project memory lookup failed")
            return {"records": layer["records"]}
        except Exception:  # noqa: BLE001 - sanitize storage failures at the HTTP boundary
            raise HTTPException(
                status_code=503, detail="DRIFT memory unavailable"
            ) from None

    @app.get("/health", dependencies=[Depends(authenticate)])
    async def health() -> dict[str, str]:
        return {"status": "ready", "adapter": "drift-readonly-v1"}

    @app.post("/memory/search", dependencies=[Depends(authenticate)])
    def memory_search(body: MemoryQuery) -> dict[str, str]:
        # Import only on use: no substitute memory store or synthetic response.
        try:
            from drift.core.mcp_server import memory_search as production_memory_search

            result = production_memory_search(body.query, n_results=body.limit)
        except Exception:  # noqa: BLE001 - boundary must sanitize unexpected storage failures
            # Fail closed: never expose storage paths, credentials or stack traces.
            raise HTTPException(
                status_code=503, detail="DRIFT memory unavailable"
            ) from None
        return {"result": result}

    return app
