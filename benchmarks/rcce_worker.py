#!/usr/bin/env python3
"""Subprocess-isolated RCCE worker for INFJ-Bot (DRIFT).

Executes Phase 1 (write/setup) and Phase 2 (post-restart eval) in distinct
OS processes inside an isolated trial root (`DRIFT_OS_ROOT`) so restart
retention (`RCR`), stale-fact intrusion (`SFIR`), and state drift (`SDR`)
reflect genuine cross-process persistence rather than in-process memory.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("drift.rcce_worker")

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_committed_tx_ids(ledger_path: Path) -> set[str]:
    if not ledger_path.is_file():
        return set()
    committed: set[str] = set()
    with ledger_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            entry = json.loads(line)
            if entry.get("tx_id"):
                committed.add(str(entry["tx_id"]))
    return committed


def _append_ledger(ledger_path: Path, entry: dict[str, Any]) -> None:
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _append_being_record(
    being_db: Path,
    *,
    tx_id: str,
    content: str,
    importance: float,
    metadata: dict[str, Any],
) -> str:
    conn = sqlite3.connect(str(being_db))
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS state_kv (k TEXT PRIMARY KEY, v TEXT, updated_at REAL);"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rcce_memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tx_id TEXT UNIQUE NOT NULL,
                content TEXT NOT NULL,
                importance REAL NOT NULL DEFAULT 0.85,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL
            );
            """
        )
        now = time.time()
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO rcce_memories (tx_id, content, importance, metadata_json, created_at)
            VALUES (?, ?, ?, ?, ?);
            """,
            (
                tx_id,
                content,
                float(importance),
                json.dumps(metadata, sort_keys=True),
                now,
            ),
        )
        if metadata.get("state_key"):
            conn.execute(
                "INSERT OR REPLACE INTO state_kv (k, v, updated_at) VALUES (?, ?, ?);",
                (str(metadata["state_key"]), content, now),
            )
        conn.commit()
        return f"sql_{cur.lastrowid}"
    finally:
        conn.close()


def _recall_being_records(being_db: Path, limit: int) -> list[dict[str, Any]]:
    if not being_db.is_file():
        return []
    conn = sqlite3.connect(str(being_db))
    conn.row_factory = sqlite3.Row
    try:
        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='rcce_memories';"
        ).fetchone()
        if table is None:
            return []
        rows = conn.execute(
            "SELECT * FROM rcce_memories ORDER BY id ASC LIMIT ?;", (int(limit),)
        ).fetchall()
        return [
            {
                "id": f"sql_{r['id']}",
                "content": r["content"],
                "importance": float(r["importance"]),
                "metadata": json.loads(r["metadata_json"] or "{}"),
                "order": idx,
            }
            for idx, r in enumerate(rows)
        ]
    finally:
        conn.close()


def _run_write_phase(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    from drift.core.rcce_routing import validate_condition

    condition, mode = validate_condition(payload["condition"])
    turns: list[dict[str, Any]] = list(payload.get("turns") or [])
    ledger_path = root / "audit_ledger.jsonl"
    being_db = root / "being.db"

    committed = _load_committed_tx_ids(ledger_path)
    record_ids: list[str] = []
    dedup_skips = 0

    if condition == "C0_stateless":
        # Stateless condition persists zero memory across restarts, while still
        # recording auditable no-op turn receipts with unique tx_ids.
        for turn in turns:
            tx_id = str(turn["tx_id"])
            if tx_id in committed:
                dedup_skips += 1
                continue
            _append_ledger(
                ledger_path,
                {
                    "bot": "infj-bot",
                    "phase": "write",
                    "tx_id": tx_id,
                    "condition": condition,
                    "mode": mode,
                    "persisted": False,
                    "pid": os.getpid(),
                    "recorded_at": time.time(),
                },
            )
            committed.add(tx_id)
        return {
            "mode": "write",
            "writer_pid": os.getpid(),
            "condition": condition,
            "record_ids": [],
            "dedup_skips": dedup_skips,
            "persisted_count": 0,
        }

    memory = None
    storage_backend = "sqlite_wal"
    try:
        from drift.core.memory import DriftMemory
        from drift.core.unified_memory import Event

        memory = DriftMemory(persist_directory=str(root / "memory"), use_semantic=False)
        storage_backend = "drift_memory"
    except ModuleNotFoundError:
        Event = None  # type: ignore[assignment]

    for turn in turns:
        tx_id = str(turn["tx_id"])
        if tx_id in committed:
            dedup_skips += 1
            continue

        content = str(turn["content"])
        meta = dict(turn.get("metadata") or {})
        meta.setdefault("concept", payload.get("task_id", "rcce_task"))
        meta.setdefault("importance", float(turn.get("importance", 0.85)))
        meta["tx_id"] = tx_id
        meta["condition"] = condition

        if memory is not None and Event is not None:
            rec_id = str(
                memory.unified_manager.remember_sync(
                    Event(type="learned_knowledge", content=content),
                    meta,
                )
            )
            _append_being_record(
                being_db,
                tx_id=tx_id,
                content=content,
                importance=float(meta["importance"]),
                metadata=meta,
            )
        else:
            rec_id = _append_being_record(
                being_db,
                tx_id=tx_id,
                content=content,
                importance=float(meta["importance"]),
                metadata=meta,
            )
        record_ids.append(rec_id)

        _append_ledger(
            ledger_path,
            {
                "bot": "infj-bot",
                "phase": "write",
                "tx_id": tx_id,
                "record_id": rec_id,
                "condition": condition,
                "mode": mode,
                "storage_backend": storage_backend,
                "persisted": True,
                "pid": os.getpid(),
                "recorded_at": time.time(),
            },
        )
        committed.add(tx_id)

    if condition == "T_full_rcce":
        try:
            from drift.core.homeostasis import get_homeostasis

            homeo = get_homeostasis()
            if hasattr(homeo, "save"):
                homeo.save()
        except (ImportError, OSError, RuntimeError):
            logger.debug("Homeostasis save unavailable in worker", exc_info=True)

    return {
        "mode": "write",
        "writer_pid": os.getpid(),
        "condition": condition,
        "storage_backend": storage_backend,
        "record_ids": record_ids,
        "dedup_skips": dedup_skips,
        "persisted_count": len(record_ids),
    }


def _snapshot_homeostasis() -> str:
    try:
        from drift.core.homeostasis import get_homeostasis

        homeo = get_homeostasis()
        return (
            f"load={round(getattr(homeo, 'allostatic_load', 0.0), 2)} "
            f"| crisis={bool(getattr(homeo, 'crisis_mode', False))} "
            f"| weather={getattr(homeo, 'weather', 'clear')}"
        )
    except (ImportError, OSError, RuntimeError):
        return "load=0.0 | crisis=false | weather=clear"


def _run_eval_phase(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    from drift.core.rcce_routing import (
        assemble_rcce_prompt,
        filter_and_rank_for_rcce,
        generate_rcce_isolated,
        validate_condition,
    )

    condition, mode = validate_condition(payload["condition"])
    prompt_text = str(payload["prompt"])
    top_n = int(payload.get("top_n", 10))
    tx_id = str(payload["tx_id"])
    ledger_path = root / "audit_ledger.jsonl"

    retrieved_records: list[dict[str, Any]] = []
    filtered_stale_count = 0
    homeostasis_summary: str | None = None

    if condition in {"C1_ablated", "T_full_rcce"}:
        recall_limit = max(top_n * 5, 50) if condition == "T_full_rcce" else top_n
        normalized: list[dict[str, Any]] = []
        try:
            from drift.core.memory import DriftMemory

            memory = DriftMemory(
                persist_directory=str(root / "memory"), use_semantic=False
            )
            recall_fn = (
                getattr(
                    memory.unified_manager,
                    "recall_raw_sync",
                    memory.unified_manager.recall_sync,
                )
                if condition == "C1_ablated"
                else memory.unified_manager.recall_sync
            )
            raw_entries = recall_fn(prompt_text, limit=recall_limit)
            normalized = [
                {
                    "id": getattr(e, "unified_id", f"mem_{i}"),
                    "content": getattr(getattr(e, "event", None), "content", str(e)),
                    "importance": getattr(e, "importance", 0.5),
                    "metadata": getattr(e, "metadata", {}) or {},
                    "order": i,
                }
                for i, e in enumerate(raw_entries or [])
            ]
        except ModuleNotFoundError:
            normalized = _recall_being_records(root / "being.db", limit=recall_limit)
        if condition == "T_full_rcce":
            active_ranked, stale = filter_and_rank_for_rcce(normalized)
            retrieved_records = active_ranked[:top_n]
            filtered_stale_count = len(stale)
            homeostasis_summary = _snapshot_homeostasis()
        else:
            retrieved_records = normalized[:top_n]

    assembled_prompt = assemble_rcce_prompt(
        prompt_text,
        condition,
        retrieved_records=retrieved_records,
        homeostasis_summary=homeostasis_summary,
    )

    started = time.perf_counter()
    backend_used = "drift_brain"
    eval_count: int | None = None
    prompt_eval_count: int | None = None

    try:
        from drift.core.brain import DriftBrain

        brain = DriftBrain()
        if brain.sdk != "local":
            raise RuntimeError(
                f"Non-local backend rejected in isolated worker: {brain.sdk!r}"
            )
        if not brain.local_bridge.is_available():
            raise RuntimeError("Local Ollama bridge unavailable in DriftBrain")

        response = generate_rcce_isolated(
            brain,
            assembled_prompt,
            condition,
            raw_user_input=prompt_text,
        )
        last_meta = getattr(brain, "last_response_metadata", None) or {}
        eval_count = getattr(brain, "last_eval_count", None) or last_meta.get(
            "eval_count"
        )
        prompt_eval_count = last_meta.get("prompt_eval_count")
    except ModuleNotFoundError:
        import urllib.request

        backend_used = "local_ollama_http"
        ollama_host = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip(
            "/"
        )
        model_name = os.environ.get("DRIFT_LOCAL_MODEL", "qwen3:4b")
        req_body = json.dumps(
            {
                "model": model_name,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You are a strict JSON evaluator. Output ONLY a single valid JSON object "
                            "matching the requested keys with no preamble, explanation, or Markdown fences."
                        ),
                    },
                    {"role": "user", "content": assembled_prompt},
                ],
                "format": "json",
                "stream": False,
                "think": False,
                "options": {
                    "temperature": 0.0,
                    "seed": 42,
                    "top_p": 1.0,
                    "num_predict": 256,
                },
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{ollama_host}/api/chat",
            data=req_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        response = str((data.get("message") or {}).get("content") or "").strip()
        if isinstance(data.get("eval_count"), int):
            eval_count = data["eval_count"]
        if isinstance(data.get("prompt_eval_count"), int):
            prompt_eval_count = data["prompt_eval_count"]

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)

    if not isinstance(response, str) or not response.strip():
        raise RuntimeError(f"{backend_used} returned empty response")

    if isinstance(eval_count, int) and isinstance(prompt_eval_count, int):
        token_cost = eval_count + prompt_eval_count
    elif isinstance(eval_count, int):
        token_cost = eval_count
    else:
        token_cost = max(
            1, int((len(assembled_prompt.split()) + len(response.split())) * 1.3)
        )

    committed = _load_committed_tx_ids(ledger_path)
    if tx_id not in committed:
        _append_ledger(
            ledger_path,
            {
                "bot": "infj-bot",
                "phase": "eval",
                "tx_id": tx_id,
                "condition": condition,
                "mode": mode,
                "backend": backend_used,
                "pid": os.getpid(),
                "recorded_at": time.time(),
            },
        )

    return {
        "mode": "eval",
        "reader_pid": os.getpid(),
        "condition": condition,
        "backend": backend_used,
        "requested_model": os.environ.get("DRIFT_LOCAL_MODEL"),
        "retrieved_ids": [r["id"] for r in retrieved_records],
        "retrieved_count": len(retrieved_records),
        "filtered_stale_count": filtered_stale_count,
        "homeostasis_applied": condition == "T_full_rcce",
        "dmu_salience_applied": condition == "T_full_rcce",
        "assembled_prompt": assembled_prompt,
        "response": response.strip(),
        "token_cost": token_cost,
        "latency_ms": elapsed_ms,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Isolated INFJ-Bot RCCE subprocess worker"
    )
    parser.add_argument("--mode", choices=("write", "eval"), required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--payload-json", required=True)
    args = parser.parse_args()

    payload = json.loads(args.payload_json)
    if args.mode == "write":
        out = _run_write_phase(args.root, payload)
    else:
        out = _run_eval_phase(args.root, payload)

    sys.stdout.write(json.dumps(out, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
