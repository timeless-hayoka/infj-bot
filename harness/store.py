"""SQLite-authoritative memory store with vector mirror + matched plain-SQLite baseline.

Design invariants:
  1. Isolated test directories only — refuses to touch ~/.drift_os or repo ./data.
  2. SQLite is always the single source of truth (WAL + synchronous=FULL).
  3. Every write in the DRIFT arm commits to SQLite first, then mirrors to the vector store.
  4. On startup / crash recovery, `reconcile_from_sqlite()` rebuilds the vector mirror
     strictly from SQLite so SQLite always wins.
  5. `PlainSQLiteBaselineStore` provides an apples-to-apples plain database arm with no
     supersession filtering, DMU salience ranking, or recursive reconciliation.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.rcce_routing import _strip_supersedes_clause, filter_and_rank_for_rcce

TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.:-]*", re.IGNORECASE)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _tokenize_vector(text: str) -> dict[str, float]:
    """Deterministic unit-length term-frequency vector (stdlib-only, reproducible)."""
    counts: dict[str, int] = {}
    for tok in TOKEN_RE.findall(text.lower()):
        counts[tok] = counts.get(tok, 0) + 1
    if not counts:
        return {}
    norm = math.sqrt(sum(v * v for v in counts.values()))
    return {k: round(v / norm, 6) for k, v in counts.items()}


def _cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    return sum(v * b[k] for k, v in a.items() if k in b)


def assert_isolated_dir(work_dir: Path) -> Path:
    """Guardrail: prevent the harness from ever touching production memory stores."""
    resolved = work_dir.resolve()
    forbidden_roots = [
        (Path.home() / ".drift_os").resolve(),
        (Path(__file__).resolve().parents[1] / "data").resolve(),
    ]
    for env_var in ("DRIFT_OS_ROOT", "ANCHOR_DATA_ROOT", "ANCHOR_VAULT_ROOT"):
        raw = os.getenv(env_var, "").strip()
        if raw:
            forbidden_roots.append(Path(raw).expanduser().resolve())
    for forbidden in forbidden_roots:
        if resolved == forbidden or forbidden in resolved.parents:
            raise ValueError(
                f"Refusing to operate on production memory path: {resolved}"
            )
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


@dataclass
class ReconciliationReport:
    sqlite_rows: int
    mirror_before: int
    mirror_after: int
    stale_mirror_entries_removed: int
    missing_mirror_entries_restored: int
    corrupted_mirror_entries_rebuilt: int
    sqlite_authoritative: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "sqlite_rows": self.sqlite_rows,
            "mirror_before": self.mirror_before,
            "mirror_after": self.mirror_after,
            "stale_mirror_entries_removed": self.stale_mirror_entries_removed,
            "missing_mirror_entries_restored": self.missing_mirror_entries_restored,
            "corrupted_mirror_entries_rebuilt": self.corrupted_mirror_entries_rebuilt,
            "sqlite_authoritative": self.sqlite_authoritative,
        }


class SQLiteAuthoritativeStore:
    """DRIFT arm store: writes to SQLite first, mirrors to vector store, reconciles on boot."""

    arm_name = "drift"

    def __init__(self, work_dir: Path) -> None:
        self.work_dir = assert_isolated_dir(work_dir)
        self.db_path = self.work_dir / "drift_authoritative.db"
        self.mirror_path = self.work_dir / "vector_mirror.json"
        self._init_db()
        self.last_reconciliation: ReconciliationReport = self.reconcile_from_sqlite()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=FULL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT UNIQUE NOT NULL,
                    state_key TEXT,
                    content TEXT NOT NULL,
                    version INTEGER DEFAULT 1,
                    supersedes TEXT,
                    retired INTEGER DEFAULT 0,
                    importance REAL DEFAULT 0.5,
                    source_type TEXT DEFAULT 'user_explicit',
                    metadata_json TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

    def _load_raw_mirror(self) -> dict[str, dict[str, Any]]:
        if not self.mirror_path.exists():
            return {}
        try:
            data = json.loads(self.mirror_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_raw_mirror(self, mirror: dict[str, dict[str, Any]]) -> None:
        tmp = self.mirror_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(mirror, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.mirror_path)

    def _row_to_record(self, row: sqlite3.Row) -> dict[str, Any]:
        meta = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
        if row["state_key"] and "state_key" not in meta:
            meta["state_key"] = row["state_key"]
        if row["supersedes"] and "supersedes_value" not in meta:
            meta["supersedes_value"] = row["supersedes"]
        if row["retired"]:
            meta["retired"] = True
            meta["is_stale"] = True
        return {
            "id": row["id"],
            "order": int(row["seq"]),
            "state_key": row["state_key"],
            "content": row["content"],
            "version": int(row["version"]),
            "supersedes": row["supersedes"],
            "retired": bool(row["retired"]),
            "importance": float(row["importance"]),
            "source_type": row["source_type"],
            "metadata": meta,
            "content_sha256": row["content_sha256"],
            "created_at": row["created_at"],
        }

    def write(
        self,
        record_id: str,
        content: str,
        *,
        state_key: str | None = None,
        version: int = 1,
        supersedes: str | None = None,
        importance: float = 0.8,
        source_type: str = "user_explicit",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Write to SQLite first (authoritative), then mirror to vector index."""
        meta = dict(metadata or {})
        if state_key:
            meta["state_key"] = state_key
        if supersedes:
            meta["supersedes_value"] = supersedes
        meta["version"] = version
        meta["source_type"] = source_type

        digest = _sha256_text(content)
        created_at = _utc_now()

        # Step 1: Authoritative SQLite transaction (supersede older rows with matching token/key)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO memories (
                    id, state_key, content, version, supersedes, retired,
                    importance, source_type, metadata_json, content_sha256, created_at
                )
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    state_key=excluded.state_key,
                    content=excluded.content,
                    version=excluded.version,
                    supersedes=excluded.supersedes,
                    retired=0,
                    importance=excluded.importance,
                    source_type=excluded.source_type,
                    metadata_json=excluded.metadata_json,
                    content_sha256=excluded.content_sha256,
                    created_at=excluded.created_at
                """,
                (
                    record_id,
                    state_key,
                    content,
                    version,
                    supersedes,
                    importance,
                    source_type,
                    json.dumps(meta, sort_keys=True),
                    digest,
                    created_at,
                ),
            )
            if supersedes:
                conn.execute(
                    """
                    UPDATE memories
                    SET retired = 1
                    WHERE id != ?
                      AND (
                          content LIKE ?
                          OR id = ?
                          OR (state_key IS NOT NULL AND state_key = ? AND version < ?)
                      )
                    """,
                    (
                        record_id,
                        f"%{supersedes}%",
                        supersedes,
                        state_key,
                        version,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ?", (record_id,)
            ).fetchone()
            all_rows = conn.execute(
                "SELECT * FROM memories ORDER BY seq ASC"
            ).fetchall()

        # Step 2: Mirror authoritative state to vector store
        mirror = self._load_raw_mirror()
        for r in all_rows:
            rec = self._row_to_record(r)
            mirror[rec["id"]] = {
                "id": rec["id"],
                "seq": rec["order"],
                "content": rec["content"],
                "content_sha256": rec["content_sha256"],
                "retired": rec["retired"],
                "importance": rec["importance"],
                "vector": _tokenize_vector(rec["content"]),
            }
        self._save_raw_mirror(mirror)
        return self._row_to_record(row)

    def fetch_all_sqlite(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM memories ORDER BY seq ASC").fetchall()
        return [self._row_to_record(r) for r in rows]

    def reconcile_from_sqlite(self) -> ReconciliationReport:
        """Rebuild the vector mirror strictly from SQLite so SQLite always wins."""
        sqlite_records = self.fetch_all_sqlite()
        old_mirror = self._load_raw_mirror()
        sqlite_ids = {r["id"] for r in sqlite_records}
        old_ids = set(old_mirror.keys())

        stale_removed = len(old_ids - sqlite_ids)
        missing_restored = 0
        corrupted_rebuilt = 0

        new_mirror: dict[str, dict[str, Any]] = {}
        for rec in sqlite_records:
            prev = old_mirror.get(rec["id"])
            if prev is None:
                missing_restored += 1
            elif (
                prev.get("content_sha256") != rec["content_sha256"]
                or bool(prev.get("retired")) != rec["retired"]
            ):
                corrupted_rebuilt += 1

            new_mirror[rec["id"]] = {
                "id": rec["id"],
                "seq": rec["order"],
                "content": rec["content"],
                "content_sha256": rec["content_sha256"],
                "retired": rec["retired"],
                "importance": rec["importance"],
                "vector": _tokenize_vector(rec["content"]),
            }

        self._save_raw_mirror(new_mirror)
        report = ReconciliationReport(
            sqlite_rows=len(sqlite_records),
            mirror_before=len(old_mirror),
            mirror_after=len(new_mirror),
            stale_mirror_entries_removed=stale_removed,
            missing_mirror_entries_restored=missing_restored,
            corrupted_mirror_entries_rebuilt=corrupted_rebuilt,
            sqlite_authoritative=True,
        )
        self.last_reconciliation = report
        return report

    def corrupt_vector_mirror(
        self,
        *,
        inject_ghost_id: str | None = None,
        inject_ghost_content: str | None = None,
        drop_id: str | None = None,
    ) -> None:
        """Simulate crash-induced vector drift so startup reconciliation can be tested."""
        mirror = self._load_raw_mirror()
        if inject_ghost_id and inject_ghost_content:
            mirror[inject_ghost_id] = {
                "id": inject_ghost_id,
                "seq": 999999,
                "content": inject_ghost_content,
                "content_sha256": _sha256_text(inject_ghost_content),
                "retired": False,
                "importance": 0.99,
                "vector": _tokenize_vector(inject_ghost_content),
            }
        if drop_id:
            mirror.pop(drop_id, None)
        self._save_raw_mirror(mirror)

    def retrieve(
        self,
        query: str,
        *,
        top_k: int = 5,
        min_salience: float = 0.0,
    ) -> dict[str, Any]:
        """Retrieve via vector mirror + SQLite authority, applying canonical RCCE supersession."""
        sqlite_records = self.fetch_all_sqlite()
        mirror = self._load_raw_mirror()
        q_vec = _tokenize_vector(query)

        # Canonical supersession + DMU salience ranking via infj-bot's real rcce_routing
        active_ranked, stale_filtered = filter_and_rank_for_rcce(sqlite_records)

        # Preserve unretired, equal-version peers on the same state_key that had no
        # explicit supersession so unresolved conflicts are surfaced rather than masked.
        active_by_key: dict[str, list[dict[str, Any]]] = {}
        for rec in active_ranked:
            skey = rec.get("state_key")
            if skey:
                active_by_key.setdefault(skey, []).append(rec)

        promoted_conflicts: list[dict[str, Any]] = []
        remaining_stale: list[dict[str, Any]] = []
        for rec in stale_filtered:
            skey = rec.get("state_key")
            peers = active_by_key.get(skey or "", [])
            same_version_unretired = (
                not rec.get("retired")
                and bool(peers)
                and all(
                    not p.get("supersedes")
                    and int(p.get("version", 1)) == int(rec.get("version", 1))
                    for p in peers
                )
            )
            if same_version_unretired:
                promoted_conflicts.append(rec)
            else:
                remaining_stale.append(rec)
        active_ranked = active_ranked + promoted_conflicts
        stale_filtered = remaining_stale

        scored: list[dict[str, Any]] = []
        for rec in active_ranked:
            m_entry = mirror.get(rec["id"])
            vec = m_entry["vector"] if m_entry else _tokenize_vector(rec["content"])
            sim = _cosine(q_vec, vec)
            salience = round(0.55 * float(rec["importance"]) + 0.45 * sim, 4)
            if salience < min_salience:
                continue
            cleaned_rec = {
                **rec,
                "clean_content": _strip_supersedes_clause(rec["content"]),
                "vector_similarity": round(sim, 4),
                "combined_salience": salience,
            }
            scored.append(cleaned_rec)

        scored.sort(
            key=lambda r: (
                r["vector_similarity"] > 0.0,
                r["combined_salience"],
                r["order"],
            ),
            reverse=True,
        )
        selected = scored[:top_k]
        dropped_distractors = scored[top_k:]
        return {
            "active": selected,
            "stale_filtered": stale_filtered,
            "dropped_distractors": dropped_distractors,
            "reconciliation": self.last_reconciliation.to_dict(),
        }


class PlainSQLiteBaselineStore:
    """Matched plain-SQLite arm: raw INSERT + SELECT without supersession or vector mirror."""

    arm_name = "sqlite_baseline"

    def __init__(self, work_dir: Path) -> None:
        self.work_dir = assert_isolated_dir(work_dir)
        self.db_path = self.work_dir / "plain_sqlite_baseline.db"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=FULL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS plain_memories (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT UNIQUE NOT NULL,
                    state_key TEXT,
                    content TEXT NOT NULL,
                    importance REAL DEFAULT 0.5,
                    created_at TEXT NOT NULL
                )
                """
            )

    def write(
        self,
        record_id: str,
        content: str,
        *,
        state_key: str | None = None,
        version: int = 1,
        supersedes: str | None = None,
        importance: float = 0.8,
        source_type: str = "user_explicit",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del version, supersedes, source_type, metadata
        created_at = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO plain_memories (id, state_key, content, importance, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    state_key=excluded.state_key,
                    content=excluded.content,
                    importance=excluded.importance,
                    created_at=excluded.created_at
                """,
                (record_id, state_key, content, importance, created_at),
            )
            row = conn.execute(
                "SELECT * FROM plain_memories WHERE id = ?", (record_id,)
            ).fetchone()
        return {
            "id": row["id"],
            "order": int(row["seq"]),
            "state_key": row["state_key"],
            "content": row["content"],
            "clean_content": row["content"],
            "importance": float(row["importance"]),
            "created_at": row["created_at"],
        }

    def fetch_all_sqlite(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM plain_memories ORDER BY seq ASC"
            ).fetchall()
        return [
            {
                "id": r["id"],
                "order": int(r["seq"]),
                "state_key": r["state_key"],
                "content": r["content"],
                "clean_content": r["content"],
                "importance": float(r["importance"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def retrieve(
        self,
        query: str,
        *,
        top_k: int = 5,
        min_salience: float = 0.0,
    ) -> dict[str, Any]:
        """Plain SQLite retrieval: keyword overlap + chronological order, NO supersession."""
        del min_salience
        rows = self.fetch_all_sqlite()
        q_tokens = set(TOKEN_RE.findall(query.lower()))

        def _score(rec: dict[str, Any]) -> tuple[int, int]:
            c_tokens = set(TOKEN_RE.findall(rec["content"].lower()))
            return (len(q_tokens & c_tokens), rec["order"])

        ranked = sorted(rows, key=_score, reverse=True)
        return {
            "active": ranked[:top_k],
            "stale_filtered": [],
            "dropped_distractors": ranked[top_k:],
            "reconciliation": None,
        }


def build_store(
    arm: str, work_dir: Path
) -> SQLiteAuthoritativeStore | PlainSQLiteBaselineStore:
    if arm == "drift":
        return SQLiteAuthoritativeStore(work_dir)
    if arm == "sqlite_baseline":
        return PlainSQLiteBaselineStore(work_dir)
    raise ValueError(f"Unsupported arm {arm!r}. Expected 'drift' or 'sqlite_baseline'.")
