#!/usr/bin/env python3
"""
drift_npc_adapter.py - Local-first NPC Memory & State Adapter for PHI // DRIFT.

Purpose:
    Exposes a lightweight, offline-capable HTTP JSON bridge and CLI so game
    engines (Godot, Unity, Unreal, Ren'Py, terminal RPGs) can store, revise,
    decay, and retrieve persistent NPC memory across save/reloads without
    cloud API fees.

Dependencies:
    Python 3.10+ standard library only.
    Optional: local Ollama server for /respond generation.

Configurable input slots (CLI flags or environment variables):
    --db-path        / DRIFT_NPC_DB         SQLite WAL file path (default: ./drift_npc.db)
    --host           / DRIFT_NPC_HOST       Bind host (default: 127.0.0.1)
    --port           / DRIFT_NPC_PORT       Bind port (default: 8765)
    --ollama-url     / DRIFT_OLLAMA_URL     Local Ollama base URL (default: http://127.0.0.1:11434)
    --ollama-model   / DRIFT_OLLAMA_MODEL   Ollama model tag (default: qwen2.5:1.5b)
    --no-llm         / (flag)               Skip Ollama call in /respond; return assembled prompt only

Quick verification:
    python3 drift_npc_adapter.py --self-check
    python3 drift_npc_adapter.py serve --db-path ./game_slot_1.db --port 8765
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DEFAULT_DB_PATH = os.environ.get("DRIFT_NPC_DB", "./drift_npc.db")
DEFAULT_HOST = os.environ.get("DRIFT_NPC_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("DRIFT_NPC_PORT", "8765"))
DEFAULT_OLLAMA_URL = os.environ.get("DRIFT_OLLAMA_URL", "http://127.0.0.1:11434")
DEFAULT_OLLAMA_MODEL = os.environ.get("DRIFT_OLLAMA_MODEL", "qwen2.5:1.5b")

BASELINE_TRUST = 0.50
BASELINE_STRESS = 0.10
BASELINE_FATIGUE = 0.05


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


def _now_ts() -> float:
    return time.time()


def _sha256_short(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


@dataclass
class NPCState:
    npc_id: str
    trust: float
    stress: float
    fatigue: float
    game_hours: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MemoryRecord:
    memory_id: int
    npc_id: str
    fact_key: str
    fact_value: str
    revision: int
    is_active: int
    supersedes_id: int | None
    confidence: float
    source_event: str
    content_hash: str
    game_hour: float
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _require_non_empty_str(data: dict[str, Any], field: str) -> str:
    raw = data.get(field)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(
            f"Missing or invalid field '{field}'. Expected non-empty string. "
            f"Example format: {{\"{field}\": \"example_value\"}}"
        )
    return raw.strip()


def _optional_float(
    data: dict[str, Any], field: str, default: float, low: float, high: float
) -> float:
    if field not in data or data[field] is None:
        return default
    try:
        val = float(data[field])
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Invalid numeric field '{field}': {data[field]!r}. "
            f"Expected float in [{low}, {high}]."
        ) from exc
    if not (low <= val <= high):
        raise ValueError(
            f"Field '{field}' value {val} out of bounds [{low}, {high}]."
        )
    return val


class NPCMemoryStore:
    """Persistent, revision-aware NPC memory store backed by SQLite WAL."""

    def __init__(self, db_path: str) -> None:
        if not db_path or not isinstance(db_path, str):
            raise ValueError("db_path must be a non-empty file path string.")
        self.db_path = db_path
        self._lock = threading.RLock()
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent and not os.path.exists(parent):
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            cur = self.conn.cursor()
            mode = cur.execute("PRAGMA journal_mode=WAL;").fetchone()
            if not mode or str(mode[0]).lower() != "wal":
                raise RuntimeError(
                    f"Failed to enable SQLite WAL mode on {self.db_path} (got {mode!r})."
                )
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS npc_state (
                    npc_id TEXT PRIMARY KEY,
                    trust REAL NOT NULL DEFAULT 0.50,
                    stress REAL NOT NULL DEFAULT 0.10,
                    fatigue REAL NOT NULL DEFAULT 0.05,
                    game_hours REAL NOT NULL DEFAULT 0.0,
                    updated_at REAL NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS npc_memory (
                    memory_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    npc_id TEXT NOT NULL,
                    fact_key TEXT NOT NULL,
                    fact_value TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    supersedes_id INTEGER NULL,
                    confidence REAL NOT NULL DEFAULT 1.0,
                    source_event TEXT NOT NULL DEFAULT 'runtime',
                    content_hash TEXT NOT NULL,
                    game_hour REAL NOT NULL DEFAULT 0.0,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (npc_id) REFERENCES npc_state(npc_id) ON DELETE CASCADE,
                    FOREIGN KEY (supersedes_id) REFERENCES npc_memory(memory_id)
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_npc_memory_active
                ON npc_memory (npc_id, fact_key, is_active);
                """
            )
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def ensure_npc(self, npc_id: str) -> NPCState:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM npc_state WHERE npc_id = ?;", (npc_id,)
            ).fetchone()
            if row is None:
                now = _now_ts()
                self.conn.execute(
                    """
                    INSERT INTO npc_state (npc_id, trust, stress, fatigue, game_hours, updated_at)
                    VALUES (?, ?, ?, ?, 0.0, ?);
                    """,
                    (npc_id, BASELINE_TRUST, BASELINE_STRESS, BASELINE_FATIGUE, now),
                )
                self.conn.commit()
                return NPCState(
                    npc_id=npc_id,
                    trust=BASELINE_TRUST,
                    stress=BASELINE_STRESS,
                    fatigue=BASELINE_FATIGUE,
                    game_hours=0.0,
                    updated_at=now,
                )
            return NPCState(
                npc_id=row["npc_id"],
                trust=float(row["trust"]),
                stress=float(row["stress"]),
                fatigue=float(row["fatigue"]),
                game_hours=float(row["game_hours"]),
                updated_at=float(row["updated_at"]),
            )

    def remember(
        self,
        npc_id: str,
        fact_key: str,
        fact_value: str,
        confidence: float = 1.0,
        source_event: str = "runtime",
        trust_delta: float = 0.0,
        stress_delta: float = 0.0,
        fatigue_delta: float = 0.0,
    ) -> MemoryRecord:
        npc_id = npc_id.strip()
        fact_key = fact_key.strip().lower()
        fact_value = fact_value.strip()
        if not npc_id or not fact_key or not fact_value:
            raise ValueError("npc_id, fact_key, and fact_value must be non-empty.")

        with self._lock:
            state = self.ensure_npc(npc_id)
            now = _now_ts()
            content_hash = _sha256_short(f"{npc_id}|{fact_key}|{fact_value}")

            cur = self.conn.cursor()
            prev = cur.execute(
                """
                SELECT memory_id, revision FROM npc_memory
                WHERE npc_id = ? AND fact_key = ? AND is_active = 1
                ORDER BY revision DESC LIMIT 1;
                """,
                (npc_id, fact_key),
            ).fetchone()

            if prev is not None:
                supersedes_id = int(prev["memory_id"])
                revision = int(prev["revision"]) + 1
                cur.execute(
                    "UPDATE npc_memory SET is_active = 0 WHERE npc_id = ? AND fact_key = ? AND is_active = 1;",
                    (npc_id, fact_key),
                )
            else:
                supersedes_id = None
                revision = 1

            cur.execute(
                """
                INSERT INTO npc_memory (
                    npc_id, fact_key, fact_value, revision, is_active,
                    supersedes_id, confidence, source_event, content_hash,
                    game_hour, created_at
                )
                VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?);
                """,
                (
                    npc_id,
                    fact_key,
                    fact_value,
                    revision,
                    supersedes_id,
                    _clamp(confidence, 0.0, 1.0),
                    source_event.strip() or "runtime",
                    content_hash,
                    state.game_hours,
                    now,
                ),
            )
            new_id = int(cur.lastrowid)

            new_trust = _clamp(state.trust + trust_delta)
            new_stress = _clamp(state.stress + stress_delta)
            new_fatigue = _clamp(state.fatigue + fatigue_delta)
            cur.execute(
                """
                UPDATE npc_state
                SET trust = ?, stress = ?, fatigue = ?, updated_at = ?
                WHERE npc_id = ?;
                """,
                (new_trust, new_stress, new_fatigue, now, npc_id),
            )
            self.conn.commit()

            return MemoryRecord(
                memory_id=new_id,
                npc_id=npc_id,
                fact_key=fact_key,
                fact_value=fact_value,
                revision=revision,
                is_active=1,
                supersedes_id=supersedes_id,
                confidence=_clamp(confidence, 0.0, 1.0),
                source_event=source_event.strip() or "runtime",
                content_hash=content_hash,
                game_hour=state.game_hours,
                created_at=now,
            )

    def tick(self, npc_id: str, hours: float) -> NPCState:
        if hours < 0:
            raise ValueError("hours must be >= 0.")
        with self._lock:
            state = self.ensure_npc(npc_id)
            if hours == 0:
                return state

            stress_decay = min(1.0, hours * 0.12)
            fatigue_decay = min(1.0, hours * 0.18)
            trust_decay = min(1.0, hours * 0.01)

            new_stress = _clamp(state.stress + (BASELINE_STRESS - state.stress) * stress_decay)
            new_fatigue = _clamp(state.fatigue + (BASELINE_FATIGUE - state.fatigue) * fatigue_decay)
            new_trust = _clamp(state.trust + (BASELINE_TRUST - state.trust) * trust_decay)
            new_hours = round(state.game_hours + hours, 4)
            now = _now_ts()

            self.conn.execute(
                """
                UPDATE npc_state
                SET trust = ?, stress = ?, fatigue = ?, game_hours = ?, updated_at = ?
                WHERE npc_id = ?;
                """,
                (new_trust, new_stress, new_fatigue, new_hours, now, npc_id),
            )
            self.conn.commit()
            return NPCState(
                npc_id=npc_id,
                trust=round(new_trust, 4),
                stress=round(new_stress, 4),
                fatigue=round(new_fatigue, 4),
                game_hours=new_hours,
                updated_at=now,
            )

    def get_active_memories(self, npc_id: str) -> list[MemoryRecord]:
        with self._lock:
            self.ensure_npc(npc_id)
            rows = self.conn.execute(
                """
                SELECT * FROM npc_memory
                WHERE npc_id = ? AND is_active = 1
                ORDER BY fact_key ASC;
                """,
                (npc_id,),
            ).fetchall()
            return [self._row_to_memory(r) for r in rows]

    def get_history(self, npc_id: str, fact_key: str) -> list[MemoryRecord]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT * FROM npc_memory
                WHERE npc_id = ? AND fact_key = ?
                ORDER BY revision ASC;
                """,
                (npc_id, fact_key.strip().lower()),
            ).fetchall()
            return [self._row_to_memory(r) for r in rows]

    def build_context(self, npc_id: str, player_message: str) -> dict[str, Any]:
        with self._lock:
            state = self.ensure_npc(npc_id)
            active = self.get_active_memories(npc_id)

        facts_block = "\n".join(
            f"- {m.fact_key} (rev {m.revision}, conf {m.confidence:.2f}): {m.fact_value}"
            for m in active
        ) or "- (no recorded facts yet)"

        tone_hints: list[str] = []
        if state.trust >= 0.70:
            tone_hints.append("warm and cooperative")
        elif state.trust <= 0.30:
            tone_hints.append("guarded and skeptical")
        else:
            tone_hints.append("neutral and observant")
        if state.stress >= 0.65:
            tone_hints.append("tense")
        if state.fatigue >= 0.65:
            tone_hints.append("weary")

        system_prompt = (
            f"You are NPC '{npc_id}' inside a game world at hour {state.game_hours:.1f}.\n"
            f"Current mood vector: trust={state.trust:.2f}, stress={state.stress:.2f}, "
            f"fatigue={state.fatigue:.2f} ({', '.join(tone_hints)}).\n"
            "Obey ONLY the active world facts below. If a fact was revised, treat the "
            "current active revision as ground truth.\n"
            "Active facts:\n"
            f"{facts_block}\n"
        )
        return {
            "npc_id": npc_id,
            "state": state.to_dict(),
            "tone_hints": tone_hints,
            "active_facts": [m.to_dict() for m in active],
            "system_prompt": system_prompt,
            "player_message": player_message,
        }

    @staticmethod
    def _row_to_memory(row: sqlite3.Row) -> MemoryRecord:
        return MemoryRecord(
            memory_id=int(row["memory_id"]),
            npc_id=str(row["npc_id"]),
            fact_key=str(row["fact_key"]),
            fact_value=str(row["fact_value"]),
            revision=int(row["revision"]),
            is_active=int(row["is_active"]),
            supersedes_id=int(row["supersedes_id"]) if row["supersedes_id"] is not None else None,
            confidence=float(row["confidence"]),
            source_event=str(row["source_event"]),
            content_hash=str(row["content_hash"]),
            game_hour=float(row["game_hour"]),
            created_at=float(row["created_at"]),
        )


def call_ollama(
    ollama_url: str,
    model: str,
    system_prompt: str,
    player_message: str,
    timeout: float = 30.0,
) -> dict[str, Any]:
    endpoint = f"{ollama_url.rstrip('/')}/api/generate"
    payload = {
        "model": model,
        "system": system_prompt,
        "prompt": player_message,
        "stream": False,
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    host = (urllib.parse.urlsplit(endpoint).hostname or "").lower()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if host in {"127.0.0.1", "localhost", "::1"}
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return {
                "ok": True,
                "model": model,
                "reply": body.get("response", "").strip(),
                "eval_count": body.get("eval_count"),
            }
    except urllib.error.URLError as exc:
        return {
            "ok": False,
            "error": f"Ollama unreachable at {endpoint}: {exc}",
            "hint": "Start Ollama locally (`ollama serve`) or pass --no-llm to inspect prompt context only.",
        }


def make_handler(
    store: NPCMemoryStore,
    ollama_url: str,
    ollama_model: str,
    use_llm: bool,
):
    class DriftNPCHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            sys.stderr.write(f"[drift-npc] {self.address_string()} - {format % args}\n")

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                raise ValueError("Empty request body. Send a JSON object with Content-Type: application/json.")
            raw = self.rfile.read(length).decode("utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise TypeError("JSON body must be an object.")
            return data

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/health":
                self._send_json(200, {
                    "ok": True,
                    "db_path": store.db_path,
                    "ollama_url": ollama_url,
                    "ollama_model": ollama_model,
                    "llm_enabled": use_llm,
                })
                return
            if path.startswith("/state/"):
                npc_id = urllib.parse.unquote(path[len("/state/"):]).strip()
                if not npc_id:
                    self._send_json(400, {"ok": False, "error": "Missing npc_id in /state/<npc_id>"})
                    return
                state = store.ensure_npc(npc_id)
                facts = [m.to_dict() for m in store.get_active_memories(npc_id)]
                self._send_json(200, {"ok": True, "state": state.to_dict(), "active_facts": facts})
                return
            if path.startswith("/history/"):
                parts = [urllib.parse.unquote(p).strip() for p in path[len("/history/"):].split("/", 1)]
                if len(parts) != 2 or not parts[0] or not parts[1]:
                    self._send_json(
                        400,
                        {"ok": False, "error": "Expected /history/<npc_id>/<fact_key>"},
                    )
                    return
                npc_id, fact_key = parts
                history = [m.to_dict() for m in store.get_history(npc_id, fact_key)]
                self._send_json(
                    200,
                    {"ok": True, "npc_id": npc_id, "fact_key": fact_key.lower(), "history": history},
                )
                return
            self._send_json(404, {
                "ok": False,
                "error": f"Unknown GET route: {path}",
                "routes": ["GET /health", "GET /state/<npc_id>", "GET /history/<npc_id>/<fact_key>"],
            })

        def do_POST(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            try:
                data = self._read_json()
                if path == "/remember":
                    rec = store.remember(
                        npc_id=_require_non_empty_str(data, "npc_id"),
                        fact_key=_require_non_empty_str(data, "fact_key"),
                        fact_value=_require_non_empty_str(data, "fact_value"),
                        confidence=_optional_float(data, "confidence", 1.0, 0.0, 1.0),
                        source_event=str(data.get("source_event", "game_event")),
                        trust_delta=_optional_float(data, "trust_delta", 0.0, -1.0, 1.0),
                        stress_delta=_optional_float(data, "stress_delta", 0.0, -1.0, 1.0),
                        fatigue_delta=_optional_float(data, "fatigue_delta", 0.0, -1.0, 1.0),
                    )
                    self._send_json(200, {"ok": True, "record": rec.to_dict()})
                    return

                if path == "/tick":
                    npc_id = _require_non_empty_str(data, "npc_id")
                    hours = _optional_float(data, "hours", 1.0, 0.0, 10000.0)
                    state = store.tick(npc_id, hours)
                    self._send_json(200, {"ok": True, "state": state.to_dict()})
                    return

                if path == "/context":
                    npc_id = _require_non_empty_str(data, "npc_id")
                    player_message = str(data.get("player_message", ""))
                    ctx = store.build_context(npc_id, player_message)
                    self._send_json(200, {"ok": True, "context": ctx})
                    return

                if path == "/respond":
                    npc_id = _require_non_empty_str(data, "npc_id")
                    player_message = _require_non_empty_str(data, "player_message")
                    ctx = store.build_context(npc_id, player_message)
                    if not use_llm:
                        self._send_json(200, {
                            "ok": True,
                            "mode": "context_only",
                            "context": ctx,
                        })
                        return
                    gen = call_ollama(
                        ollama_url=ollama_url,
                        model=ollama_model,
                        system_prompt=ctx["system_prompt"],
                        player_message=player_message,
                    )
                    self._send_json(200 if gen.get("ok") else 502, {
                        "ok": gen.get("ok", False),
                        "generation": gen,
                        "context": ctx,
                    })
                    return

                self._send_json(404, {
                    "ok": False,
                    "error": f"Unknown POST route: {path}",
                    "routes": ["POST /remember", "POST /tick", "POST /context", "POST /respond"],
                })
            except (ValueError, TypeError) as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except json.JSONDecodeError as exc:
                self._send_json(400, {"ok": False, "error": f"Malformed JSON: {exc}"})
            except (sqlite3.Error, OSError, RuntimeError) as exc:
                self._send_json(500, {"ok": False, "error": f"Internal error: {exc}"})

    return DriftNPCHandler


def run_self_check() -> int:
    """Verify WAL persistence, revision superseding, restart durability, isolation, and decay."""
    checks: list[tuple[str, bool, str]] = []

    with tempfile.TemporaryDirectory(prefix="drift_npc_check_") as tmpdir:
        db_file = os.path.join(tmpdir, "self_check.db")

        store = NPCMemoryStore(db_file)
        mode = store.conn.execute("PRAGMA journal_mode;").fetchone()[0]
        checks.append(("sqlite_wal_enabled", str(mode).lower() == "wal", f"mode={mode}"))

        r1 = store.remember(
            npc_id="merchant_mara",
            fact_key="bridge_promise",
            fact_value="Player promised to defend the East Bridge at dawn.",
            source_event="quest_start",
            trust_delta=0.25,
            stress_delta=0.50,
        )
        checks.append(("initial_revision_1", r1.revision == 1 and r1.supersedes_id is None, f"rev={r1.revision}"))

        r2 = store.remember(
            npc_id="merchant_mara",
            fact_key="bridge_promise",
            fact_value="Player broke the promise and sold the East Bridge toll key.",
            source_event="quest_betrayal",
            trust_delta=-0.60,
            stress_delta=0.35,
        )
        checks.append((
            "revision_supersedes_old",
            r2.revision == 2 and r2.supersedes_id == r1.memory_id,
            f"rev={r2.revision}, supersedes={r2.supersedes_id}",
        ))

        active = store.get_active_memories("merchant_mara")
        history = store.get_history("merchant_mara", "bridge_promise")
        checks.append((
            "only_active_in_context",
            len(active) == 1 and "sold the East Bridge" in active[0].fact_value and len(history) == 2,
            f"active={len(active)}, history={len(history)}",
        ))

        store.remember("guard_bram", "bridge_promise", "Bridge is secure.")
        bram_active = store.get_active_memories("guard_bram")
        checks.append((
            "npc_memory_isolation",
            len(bram_active) == 1 and bram_active[0].fact_value == "Bridge is secure.",
            f"bram_value={bram_active[0].fact_value}",
        ))

        store.close()
        reloaded = NPCMemoryStore(db_file)
        ctx = reloaded.build_context("merchant_mara", "Do you still trust me?")
        checks.append((
            "restart_durability",
            "sold the East Bridge" in ctx["system_prompt"] and "defend the East Bridge" not in ctx["system_prompt"],
            f"tone={ctx['tone_hints']}",
        ))

        before = reloaded.ensure_npc("merchant_mara")
        after = reloaded.tick("merchant_mara", hours=6.0)
        checks.append((
            "homeostatic_decay_bounds",
            after.stress < before.stress and 0.0 <= after.trust <= 1.0 and after.game_hours == 6.0,
            f"stress {before.stress:.2f}->{after.stress:.2f}, trust={after.trust:.2f}, hrs={after.game_hours}",
        ))

        bad_input_caught = False
        try:
            _require_non_empty_str({"npc_id": "   "}, "npc_id")
        except ValueError:
            bad_input_caught = True
        checks.append(("input_validation_fails_loudly", bad_input_caught, "ValueError raised on blank npc_id"))

        reloaded.close()

    passed = sum(1 for _, ok, _ in checks if ok)
    print(f"drift_npc_adapter self-check: {passed}/{len(checks)} passed")
    for name, ok, detail in checks:
        status = "PASS" if ok else "FAIL"
        print(f"  [{status}] {name}: {detail}")

    return 0 if passed == len(checks) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="PHI // DRIFT NPC Memory & State Adapter")
    parser.add_argument("--self-check", action="store_true", help="Run built-in verification checks and exit.")
    subparsers = parser.add_subparsers(dest="command")

    serve_p = subparsers.add_parser("serve", help="Run the local HTTP bridge for game engines.")
    serve_p.add_argument("--db-path", default=DEFAULT_DB_PATH, help="SQLite WAL path (slot).")
    serve_p.add_argument("--host", default=DEFAULT_HOST, help="Bind host.")
    serve_p.add_argument("--port", type=int, default=DEFAULT_PORT, help="Bind port.")
    serve_p.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL, help="Local Ollama base URL.")
    serve_p.add_argument("--ollama-model", default=DEFAULT_OLLAMA_MODEL, help="Local Ollama model tag.")
    serve_p.add_argument("--no-llm", action="store_true", help="Disable Ollama calls (context-only mode).")

    args = parser.parse_args()

    if args.self_check:
        return run_self_check()

    if args.command == "serve":
        store = NPCMemoryStore(args.db_path)
        handler = make_handler(
            store=store,
            ollama_url=args.ollama_url,
            ollama_model=args.ollama_model,
            use_llm=not args.no_llm,
        )
        server = ThreadingHTTPServer((args.host, args.port), handler)
        print(
            f"[drift-npc] Serving http://{args.host}:{args.port} "
            f"(db={args.db_path}, llm={'off' if args.no_llm else args.ollama_model})"
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n[drift-npc] Shutting down cleanly.")
        finally:
            server.server_close()
            store.close()
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
