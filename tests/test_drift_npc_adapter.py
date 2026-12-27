"""Tests for drift_npc_adapter.py (unit + live HTTP bridge)."""

from __future__ import annotations

import concurrent.futures
import json
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from drift_npc_adapter import NPCMemoryStore, make_handler, run_self_check


def _http_json(
    base_url: str,
    path: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_builtin_self_check_passes() -> None:
    assert run_self_check() == 0


def test_http_bridge_end_to_end(tmp_path: Path) -> None:
    db_path = str(tmp_path / "slot1.db")
    store = NPCMemoryStore(db_path)
    handler = make_handler(
        store=store,
        ollama_url="http://127.0.0.1:11434",
        ollama_model="qwen2.5:1.5b",
        use_llm=False,
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # 1. Health
        status, body = _http_json(base_url, "/health")
        assert status == 200
        assert body["ok"] is True
        assert body["llm_enabled"] is False

        # 2. Initial fact
        status, r1 = _http_json(
            base_url,
            "/remember",
            method="POST",
            payload={
                "npc_id": "mara",
                "fact_key": "bridge_promise",
                "fact_value": "Promised to guard the East Bridge",
                "trust_delta": 0.2,
            },
        )
        assert status == 200
        assert r1["record"]["revision"] == 1
        assert r1["record"]["supersedes_id"] is None

        # 3. Revision supersedes old fact
        status, r2 = _http_json(
            base_url,
            "/remember",
            method="POST",
            payload={
                "npc_id": "mara",
                "fact_key": "bridge_promise",
                "fact_value": "Broke promise and sold the key",
                "trust_delta": -0.6,
                "stress_delta": 0.4,
            },
        )
        assert status == 200
        assert r2["record"]["revision"] == 2
        assert r2["record"]["supersedes_id"] == r1["record"]["memory_id"]

        # 4. Tick advances game hours and decays stress
        status, state_before = _http_json(base_url, "/state/mara")
        assert status == 200
        assert len(state_before["active_facts"]) == 1

        status, ticked = _http_json(
            base_url,
            "/tick",
            method="POST",
            payload={"npc_id": "mara", "hours": 4},
        )
        assert status == 200
        assert ticked["state"]["game_hours"] == 4.0
        assert ticked["state"]["stress"] < state_before["state"]["stress"]

        # 5. Context contains only active revision
        status, ctx_resp = _http_json(
            base_url,
            "/context",
            method="POST",
            payload={"npc_id": "mara", "player_message": "Still friends?"},
        )
        assert status == 200
        prompt = ctx_resp["context"]["system_prompt"]
        assert "Broke promise and sold the key" in prompt
        assert "Promised to guard the East Bridge" not in prompt

        # 6. Respond in --no-llm mode returns context_only
        status, respond_resp = _http_json(
            base_url,
            "/respond",
            method="POST",
            payload={"npc_id": "mara", "player_message": "Still friends?"},
        )
        assert status == 200
        assert respond_resp["mode"] == "context_only"
        assert "Broke promise and sold the key" in respond_resp["context"]["system_prompt"]

        # 7. History endpoint returns full lineage
        status, hist_resp = _http_json(base_url, "/history/mara/bridge_promise")
        assert status == 200
        assert len(hist_resp["history"]) == 2
        assert hist_resp["history"][0]["is_active"] == 0
        assert hist_resp["history"][1]["is_active"] == 1

        # 8. Validation errors fail loudly with 400
        status, err_resp = _http_json(
            base_url,
            "/remember",
            method="POST",
            payload={"npc_id": "   ", "fact_key": "k", "fact_value": "v"},
        )
        assert status == 400
        assert err_resp["ok"] is False
    finally:
        server.shutdown()
        server.server_close()
        store.close()
        thread.join(timeout=2.0)


def test_side_by_side_demo_runs_cleanly() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    demo_script = repo_root / "examples" / "npc_demo_side_by_side.py"
    result = subprocess.run(
        [sys.executable, str(demo_script)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "0 stale facts leaked into prompt" in result.stdout
    assert "rev 1 [SUPERSEDED]" in result.stdout
    assert "rev 2 [ACTIVE]" in result.stdout


def test_save_slot_isolation(tmp_path: Path) -> None:
    slot1 = NPCMemoryStore(str(tmp_path / "slot1.db"))
    slot2 = NPCMemoryStore(str(tmp_path / "slot2.db"))
    try:
        slot1.remember("mara", "bridge_promise", "Betrayed at East Bridge", trust_delta=-0.4)
        slot2.remember("mara", "bridge_promise", "Defended East Bridge", trust_delta=0.4)

        s1_facts = slot1.get_active_memories("mara")
        s2_facts = slot2.get_active_memories("mara")
        assert len(s1_facts) == 1 and s1_facts[0].fact_value == "Betrayed at East Bridge"
        assert len(s2_facts) == 1 and s2_facts[0].fact_value == "Defended East Bridge"
        assert slot1.ensure_npc("mara").trust < slot2.ensure_npc("mara").trust
    finally:
        slot1.close()
        slot2.close()


def test_concurrent_http_requests_and_error_routes(tmp_path: Path) -> None:
    db_path = str(tmp_path / "concurrent.db")
    store = NPCMemoryStore(db_path)
    handler = make_handler(
        store=store,
        ollama_url="http://127.0.0.1:11434",
        ollama_model="qwen2.5:1.5b",
        use_llm=False,
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    def worker(idx: int) -> None:
        status, body = _http_json(
            base_url,
            "/remember",
            method="POST",
            payload={
                "npc_id": f"npc_{idx}",
                "fact_key": "status",
                "fact_value": f"event_{idx}",
                "trust_delta": 0.1,
            },
        )
        assert status == 200 and body["ok"] is True
        status, _ = _http_json(
            base_url,
            "/tick",
            method="POST",
            payload={"npc_id": f"npc_{idx}", "hours": 1.0},
        )
        assert status == 200

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(worker, i) for i in range(8)]
            for fut in futures:
                fut.result(timeout=5.0)

        # Unknown GET/POST routes return structured 404 JSON
        status, body = _http_json(base_url, "/does-not-exist")
        assert status == 404 and body["ok"] is False

        status, body = _http_json(base_url, "/does-not-exist", method="POST", payload={})
        assert status == 404 and body["ok"] is False
    finally:
        server.shutdown()
        server.server_close()
        store.close()
        server_thread.join(timeout=2.0)
