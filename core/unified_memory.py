import datetime
import json
import logging
import math
import sqlite3
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import anyio
import chromadb
from drift.core.config import PERSIST_DIRECTORY

from drift.config_adapter import SQLITE_DIR, migrate_legacy_sqlite_database


def default_memory_db_path() -> Path:
    """Return the canonical SQLite location for unified memory metadata."""
    return SQLITE_DIR / "unified_memory.db"


@dataclass
class Event:
    type: str
    content: str
    timestamp: datetime.datetime = field(default_factory=datetime.datetime.now)


@dataclass
class MemoryEntry:
    unified_id: str
    event: Event
    metadata: dict[str, Any]
    score: float = 0.0


@dataclass
class PruneStats:
    chroma_deleted: int
    sqlite_deleted: int


class MemoryManager:
    """
    Phase 4: Unified Memory Spine bridging SQLite (episodic/state) and ChromaDB (semantic).
    Atomic guarantees and Ebbinghaus forgetting built-in.
    """

    def __init__(self, db_path: str | None = None, chroma_path: str | None = None):
        if db_path is None:
            canonical_db = default_memory_db_path()
            legacy_db = Path(PERSIST_DIRECTORY) / "unified_memory.db"
            migrate_legacy_sqlite_database(legacy_db, canonical_db)
            self.db_path = str(canonical_db)
        else:
            self.db_path = db_path

        if chroma_path is None:
            self.chroma_path = str(PERSIST_DIRECTORY)
        else:
            self.chroma_path = chroma_path

        self._init_sqlite()

        # Explicitly use project's default embedding function
        from drift.core.embeddings import get_default_embedding_function

        self.embedding_function = get_default_embedding_function()

        self._client = chromadb.PersistentClient(path=self.chroma_path)
        self._collection = self._client.get_or_create_collection(
            name="infj_unified_memory_v2", embedding_function=self.embedding_function
        )

    @property
    def collection(self):
        """Returns the underlying ChromaDB collection."""
        return self._collection

    def _init_sqlite(self):
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS state (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    expires_at TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS episodic (
                    unified_id TEXT PRIMARY KEY,
                    event_type TEXT,
                    content TEXT,
                    timestamp TIMESTAMP,
                    metadata TEXT,
                    salience REAL,
                    repetitions INTEGER DEFAULT 0
                )
            """)
            conn.commit()

    def remember_sync(
        self, event: Event, metadata: dict, vector: Any | None = None
    ) -> str:
        unified_id = str(uuid.uuid4())
        salience = float(metadata.get("importance", metadata.get("salience", 0.5)))

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO episodic (unified_id, event_type, content, timestamp, metadata, salience) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    unified_id,
                    event.type,
                    event.content,
                    event.timestamp.isoformat(),
                    json.dumps(metadata),
                    salience,
                ),
            )

        kwargs = {
            "documents": [event.content],
            "metadatas": [{"unified_id": unified_id, "type": event.type}],
            "ids": [unified_id],
        }
        for k, v in metadata.items():
            if isinstance(v, (str, int, float, bool)):
                kwargs["metadatas"][0][k] = v

        if vector is not None:
            kwargs["embeddings"] = [vector]
        try:
            self._collection.add(**kwargs)
        except BaseException:
            # SQLite and Chroma cannot share a transaction. Compensate so a
            # failed vector write never leaves an authoritative orphan row.
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("DELETE FROM episodic WHERE unified_id = ?", (unified_id,))
            raise
        return unified_id

    async def remember(
        self, event: Event, metadata: dict, vector: Any | None = None
    ) -> str:
        return await anyio.to_thread.run_sync(
            self.remember_sync, event, metadata, vector
        )

    def _calculate_dmu(
        self,
        t_hours: float,
        salience: float,
        repetitions: int,
        c_score: float = 0.0,
        e_score: float = 0.5,
        g_score: float = 0.5,
        social: float = 0.5,
        narrative: float = 0.5,
        moral: float = 0.5,
    ) -> float:
        """
        DRIFT Memory Utility (DMU) Function
        """
        base_tau = 7.0
        alpha = 0.85
        beta = 2.2
        gamma = 1.6
        kappa = 0.35

        t_days = t_hours / 24.0

        stability = 1.0 + kappa * math.log(1.0 + repetitions + (salience * 10.0))
        tau = base_tau * stability

        reinforcement = 1.0 + alpha * math.log(1.0 + beta * salience * repetitions)

        # When pruning, c_score is 0, so it uses g_score (goal). During recall, c_score acts as the context align.
        context_align = g_score if c_score == 0.0 else c_score
        contextual = 1.0 + gamma * social * narrative * moral * context_align

        extra = (
            1.45
            if moral > 0.7
            else 1.35
            if salience > 0.8
            else 1.25
            if social > 0.7
            else 1.0
        )

        dmu = math.exp(-t_days / tau) * reinforcement * contextual * extra
        return max(dmu, 0.0)

    @staticmethod
    def _build_chroma_where(
        visibility_scope: str | None = None,
        subject: str | None = None,
    ) -> dict[str, Any] | None:
        clauses: list[dict[str, Any]] = []
        if visibility_scope is not None:
            clauses.append({"visibility_scope": visibility_scope})
        if subject is not None:
            clauses.append({"subject": subject})
        if not clauses:
            return None
        if len(clauses) == 1:
            return clauses[0]
        return {"$and": clauses}

    @staticmethod
    def _matches_scope(
        meta: dict[str, Any],
        visibility_scope: str | None = None,
        subject: str | None = None,
    ) -> bool:
        if visibility_scope is not None and meta.get("visibility_scope") != visibility_scope:
            return False
        if subject is not None and meta.get("subject") != subject:
            return False
        return True

    def recall_sync(
        self,
        query: str,
        limit: int = 20,
        decay_weight: float = 1.0,
        *,
        visibility_scope: str | None = None,
        subject: str | None = None,
        revision_mode: str = "active",
    ) -> list[MemoryEntry]:
        where = self._build_chroma_where(
            visibility_scope=visibility_scope, subject=subject
        )
        query_kwargs: dict[str, Any] = {"query_texts": [query], "n_results": limit * 2}
        if where is not None:
            query_kwargs["where"] = where
        try:
            results = self._collection.query(**query_kwargs)
        except Exception:
            if where is None:
                raise
            # Chroma may reject n_results > matching count on some versions
            matched = self._collection.get(where=where, include=[])
            matched_n = len(matched.get("ids") or [])
            if matched_n == 0:
                return []
            query_kwargs["n_results"] = min(limit * 2, matched_n)
            results = self._collection.query(**query_kwargs)
        if not results["ids"] or not results["ids"][0]:
            return []

        chroma_ids = results["ids"][0]
        distances = results["distances"][0]

        row_map = self._episodic_rows(chroma_ids)
        entries = []
        now = datetime.datetime.now()

        for c_id, dist in zip(chroma_ids, distances):
            if c_id not in row_map:
                continue
            row = row_map[c_id]
            ts = datetime.datetime.fromisoformat(row["timestamp"])
            salience = row["salience"]
            repetitions = row["repetitions"]
            meta = json.loads(row["metadata"])
            if not self._matches_scope(
                meta, visibility_scope=visibility_scope, subject=subject
            ):
                continue

            t_hours = max(0, (now - ts).total_seconds() / 3600.0)
            sim_score = max(0.0, 1.0 - (dist * dist) / 2.0)
            boost = 0.0
            try:
                import re

                query_words = set(re.findall(r"\b\w{3,}\b", query.lower()))
                content_words = set(re.findall(r"\b\w{3,}\b", row["content"].lower()))
                overlap = query_words.intersection(content_words)
                if query_words:
                    boost = 0.2 * (len(overlap) / len(query_words))
            except Exception:
                logging.getLogger(__name__).debug(
                    "Operation failed; applying fallback", exc_info=True
                )
            sim_score = min(1.0, sim_score + boost)

            e_score = float(meta.get("emotion_intensity", meta.get("emotional", 0.5)))
            g_score = float(meta.get("importance", meta.get("goal", 0.5)))
            social = float(meta.get("social", 0.5))
            narrative = float(meta.get("narrative", 0.5))
            moral = float(meta.get("moral", 0.5))

            dmu = self._calculate_dmu(
                t_hours,
                salience,
                repetitions,
                c_score=sim_score,
                e_score=e_score,
                g_score=g_score,
                social=social,
                narrative=narrative,
                moral=moral,
            )

            # If decay_weight is used to suppress/enhance time effects, we can apply it.
            # But the DMU essentially is the final score.
            final_score = dmu * decay_weight

            event = Event(type=row["event_type"], content=row["content"], timestamp=ts)
            entries.append(
                MemoryEntry(
                    unified_id=c_id, event=event, metadata=meta, score=final_score
                )
            )

        entries.sort(key=lambda x: x.score, reverse=True)
        if revision_mode == "historical":
            resolved_ids = self.resolve_historical_revisions(
                [e.unified_id for e in entries],
                visibility_scope=visibility_scope,
                subject=subject,
            )
        else:
            resolved_ids = self.resolve_active_revisions(
                [e.unified_id for e in entries],
                visibility_scope=visibility_scope,
                subject=subject,
            )
        if resolved_ids == [e.unified_id for e in entries]:
            return entries[:limit]

        entry_by_id = {e.unified_id: e for e in entries}
        missing_ids = [uid for uid in resolved_ids if uid not in entry_by_id]
        extra_rows = self._episodic_rows(missing_ids) if missing_ids else {}
        source_max_score: dict[str, float] = {}
        for e in entries:
            sid = e.metadata.get("source_id")
            if isinstance(sid, str) and sid:
                source_max_score[sid] = max(source_max_score.get(sid, 0.0), e.score)

        resolved_entries: list[MemoryEntry] = []
        for uid in resolved_ids:
            if uid in entry_by_id:
                resolved_entries.append(entry_by_id[uid])
            elif uid in extra_rows:
                row = extra_rows[uid]
                meta = json.loads(row["metadata"])
                ts = datetime.datetime.fromisoformat(row["timestamp"])
                sid = meta.get("source_id")
                inherited_score = (
                    source_max_score.get(sid, 0.0) if isinstance(sid, str) else 0.0
                )
                resolved_entries.append(
                    MemoryEntry(
                        unified_id=uid,
                        event=Event(
                            type=row["event_type"], content=row["content"], timestamp=ts
                        ),
                        metadata=meta,
                        score=inherited_score,
                    )
                )
        return resolved_entries[:limit]

    def resolve_active_revisions(
        self,
        ids: list[str],
        *,
        visibility_scope: str | None = None,
        subject: str | None = None,
    ) -> list[str]:
        """Suppress superseded revisions for any semantically retrieved source_id.

        For retrieved records carrying both ``source_id`` (str) and integer
        ``revision`` metadata, query SQLite for the highest committed revision
        for that ``source_id``, suppress older revisions, and promote the active
        revision(s) at the source's highest rank. Multiple records tied at the
        same maximum revision are all preserved so conflicts remain visible.
        Records without ``source_id``/``revision`` metadata pass through unchanged.
        When ``visibility_scope`` or ``subject`` is provided, records outside the
        requested scope are excluded from both input candidates and promotion.
        """
        if not ids:
            return []
        rows = self._episodic_rows(ids)
        source_ids: set[str] = set()
        parsed_meta: dict[str, dict] = {}
        scoped_ids: list[str] = []
        for uid in ids:
            row = rows.get(uid)
            if not row:
                continue
            try:
                meta = (
                    json.loads(row["metadata"])
                    if isinstance(row["metadata"], str)
                    else {}
                )
            except (TypeError, json.JSONDecodeError):
                meta = {}
            if not self._matches_scope(
                meta, visibility_scope=visibility_scope, subject=subject
            ):
                continue
            scoped_ids.append(uid)
            parsed_meta[uid] = meta
            sid = meta.get("source_id")
            rev = meta.get("revision")
            if (
                isinstance(sid, str)
                and sid
                and isinstance(rev, int)
                and not isinstance(rev, bool)
            ):
                source_ids.add(sid)

        if not source_ids:
            return list(scoped_ids)

        placeholders = ",".join("?" * len(source_ids))
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            all_source_rows = conn.execute(
                f"SELECT unified_id, metadata FROM episodic "
                f"WHERE json_extract(metadata, '$.source_id') IN ({placeholders}) "
                f"ORDER BY rowid ASC",
                sorted(source_ids),
            ).fetchall()

        active_by_source: dict[str, list[str]] = {}
        max_rev_by_source: dict[str, int] = {}
        for srow in all_source_rows:
            try:
                smeta = (
                    json.loads(srow["metadata"])
                    if isinstance(srow["metadata"], str)
                    else {}
                )
            except (TypeError, json.JSONDecodeError):
                continue
            if not self._matches_scope(
                smeta, visibility_scope=visibility_scope, subject=subject
            ):
                continue
            sid = smeta.get("source_id")
            rev = smeta.get("revision")
            if not (
                isinstance(sid, str)
                and sid in source_ids
                and isinstance(rev, int)
                and not isinstance(rev, bool)
            ):
                continue
            cur_max = max_rev_by_source.get(sid)
            if cur_max is None or rev > cur_max:
                max_rev_by_source[sid] = rev
                active_by_source[sid] = [srow["unified_id"]]
            elif rev == cur_max:
                active_by_source[sid].append(srow["unified_id"])

        resolved: list[str] = []
        seen_uids: set[str] = set()
        emitted_sources: set[str] = set()
        for uid in scoped_ids:
            meta = parsed_meta.get(uid, {})
            sid = meta.get("source_id")
            rev = meta.get("revision")
            if (
                isinstance(sid, str)
                and sid in active_by_source
                and isinstance(rev, int)
                and not isinstance(rev, bool)
            ):
                if sid in emitted_sources:
                    continue
                emitted_sources.add(sid)
                for active_uid in active_by_source[sid]:
                    if active_uid not in seen_uids:
                        seen_uids.add(active_uid)
                        resolved.append(active_uid)
            else:
                if uid not in seen_uids:
                    seen_uids.add(uid)
                    resolved.append(uid)
        return resolved

    def resolve_historical_revisions(
        self,
        ids: list[str],
        *,
        visibility_scope: str | None = None,
        subject: str | None = None,
    ) -> list[str]:
        """Promote superseded (historical) revisions for historical belief queries.

        For retrieved records carrying ``source_id`` and integer ``revision``
        within the requested ``visibility_scope`` / ``subject``, returns older
        revisions (``revision < max_revision``) ordered chronologically so
        historical recall recovers prior beliefs without mixing in the current
        superseding revision.
        """
        if not ids:
            return []
        rows = self._episodic_rows(ids)
        source_ids: set[str] = set()
        parsed_meta: dict[str, dict] = {}
        scoped_ids: list[str] = []
        for uid in ids:
            row = rows.get(uid)
            if not row:
                continue
            try:
                meta = (
                    json.loads(row["metadata"])
                    if isinstance(row["metadata"], str)
                    else {}
                )
            except (TypeError, json.JSONDecodeError):
                meta = {}
            if not self._matches_scope(
                meta, visibility_scope=visibility_scope, subject=subject
            ):
                continue
            scoped_ids.append(uid)
            parsed_meta[uid] = meta
            sid = meta.get("source_id")
            rev = meta.get("revision")
            if (
                isinstance(sid, str)
                and sid
                and isinstance(rev, int)
                and not isinstance(rev, bool)
            ):
                source_ids.add(sid)

        if not source_ids:
            return list(scoped_ids)

        placeholders = ",".join("?" * len(source_ids))
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            all_source_rows = conn.execute(
                f"SELECT unified_id, metadata FROM episodic "
                f"WHERE json_extract(metadata, '$.source_id') IN ({placeholders}) "
                f"ORDER BY rowid ASC",
                sorted(source_ids),
            ).fetchall()

        revs_by_source: dict[str, list[tuple[int, str]]] = {}
        max_rev_by_source: dict[str, int] = {}
        for srow in all_source_rows:
            try:
                smeta = (
                    json.loads(srow["metadata"])
                    if isinstance(srow["metadata"], str)
                    else {}
                )
            except (TypeError, json.JSONDecodeError):
                continue
            if not self._matches_scope(
                smeta, visibility_scope=visibility_scope, subject=subject
            ):
                continue
            sid = smeta.get("source_id")
            rev = smeta.get("revision")
            if not (
                isinstance(sid, str)
                and sid in source_ids
                and isinstance(rev, int)
                and not isinstance(rev, bool)
            ):
                continue
            revs_by_source.setdefault(sid, []).append((rev, srow["unified_id"]))
            cur_max = max_rev_by_source.get(sid)
            if cur_max is None or rev > cur_max:
                max_rev_by_source[sid] = rev

        historical_by_source: dict[str, list[str]] = {}
        for sid, items in revs_by_source.items():
            max_rev = max_rev_by_source[sid]
            older = [uid for rev, uid in items if rev < max_rev]
            if older:
                historical_by_source[sid] = older
            elif items:
                # Single-revision lineage (never superseded): the original/only
                # revision is itself the historical record.
                historical_by_source[sid] = [uid for _rev, uid in items]

        resolved: list[str] = []
        seen_uids: set[str] = set()
        emitted_sources: set[str] = set()
        for uid in scoped_ids:
            meta = parsed_meta.get(uid, {})
            sid = meta.get("source_id")
            rev = meta.get("revision")
            if (
                isinstance(sid, str)
                and sid in historical_by_source
                and isinstance(rev, int)
                and not isinstance(rev, bool)
            ):
                if sid in emitted_sources:
                    continue
                emitted_sources.add(sid)
                for hist_uid in historical_by_source[sid]:
                    if hist_uid not in seen_uids:
                        seen_uids.add(hist_uid)
                        resolved.append(hist_uid)
            elif not (isinstance(sid, str) and sid in max_rev_by_source):
                if uid not in seen_uids:
                    seen_uids.add(uid)
                    resolved.append(uid)
        return resolved

    def detect_revision_conflicts(self, ids: list[str]) -> dict[str, int]:
        """Return ``{source_id: revision}`` for any source_id with conflicting content at the same revision."""
        if not ids:
            return {}
        rows = self._episodic_rows(ids)
        contents_by_key: dict[tuple[str, int], set[str]] = {}
        for uid in ids:
            row = rows.get(uid)
            if not row:
                continue
            try:
                meta = (
                    json.loads(row["metadata"])
                    if isinstance(row["metadata"], str)
                    else {}
                )
            except (TypeError, json.JSONDecodeError):
                continue
            sid = meta.get("source_id")
            rev = meta.get("revision")
            if (
                isinstance(sid, str)
                and sid
                and isinstance(rev, int)
                and not isinstance(rev, bool)
            ):
                text = (row.get("content") or "").strip()
                contents_by_key.setdefault((sid, rev), set()).add(text)

        return {
            sid: rev for (sid, rev), texts in contents_by_key.items() if len(texts) >= 2
        }

    def recall_raw_sync(self, query: str, limit: int = 20) -> list[MemoryEntry]:
        """Raw top-N similarity recall without DMU decay, salience, or affective weighting."""
        results = self._collection.query(query_texts=[query], n_results=limit * 2)
        if not results["ids"] or not results["ids"][0]:
            return []

        chroma_ids = results["ids"][0]
        distances = results["distances"][0]
        row_map = self._episodic_rows(chroma_ids)
        entries: list[MemoryEntry] = []

        for c_id, dist in zip(chroma_ids, distances):
            if c_id not in row_map:
                continue
            row = row_map[c_id]
            ts = datetime.datetime.fromisoformat(row["timestamp"])
            meta = json.loads(row["metadata"])
            sim_score = max(0.0, 1.0 - (dist * dist) / 2.0)
            event = Event(type=row["event_type"], content=row["content"], timestamp=ts)
            entries.append(
                MemoryEntry(
                    unified_id=c_id, event=event, metadata=meta, score=sim_score
                )
            )
            if len(entries) >= limit:
                break

        return entries

    def _episodic_rows(self, ids: list[str]) -> dict[str, dict]:
        if not ids:
            return {}
        placeholders = ",".join("?" * len(ids))
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"SELECT * FROM episodic WHERE unified_id IN ({placeholders})",
                ids,
            ).fetchall()
        return {row["unified_id"]: dict(row) for row in rows}

    def get_contents_by_id(
        self, ids: list[str], *, event_type: str | None = None
    ) -> dict[str, str]:
        """Read canonical text for candidates that still exist in SQLite."""
        return {
            key: row["content"]
            for key, row in self._episodic_rows(ids).items()
            if event_type is None or row["event_type"] == event_type
        }

    async def recall(
        self,
        query: str,
        limit: int = 20,
        decay_weight: float = 1.0,
        *,
        visibility_scope: str | None = None,
        subject: str | None = None,
        revision_mode: str = "active",
    ) -> list[MemoryEntry]:
        return await anyio.to_thread.run_sync(
            lambda: self.recall_sync(
                query,
                limit=limit,
                decay_weight=decay_weight,
                visibility_scope=visibility_scope,
                subject=subject,
                revision_mode=revision_mode,
            )
        )

    def get_recent_sync(self, event_type: str, limit: int = 5) -> list[MemoryEntry]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM episodic WHERE event_type = ? ORDER BY timestamp DESC LIMIT ?",
                (event_type, limit),
            ).fetchall()

            entries = []
            for row in rows:
                ts = datetime.datetime.fromisoformat(row["timestamp"])
                event = Event(
                    type=row["event_type"], content=row["content"], timestamp=ts
                )
                meta = json.loads(row["metadata"])
                # Recent entries don't have a semantic score, just order by recency
                entries.append(
                    MemoryEntry(
                        unified_id=row["unified_id"],
                        event=event,
                        metadata=meta,
                        score=1.0,
                    )
                )
            return entries

    async def get_recent(self, event_type: str, limit: int = 5) -> list[MemoryEntry]:
        return await anyio.to_thread.run_sync(self.get_recent_sync, event_type, limit)

    def count_sync(self, event_type: str | None = None) -> int:
        with sqlite3.connect(self.db_path) as conn:
            if event_type:
                return conn.execute(
                    "SELECT COUNT(*) FROM episodic WHERE event_type = ?", (event_type,)
                ).fetchone()[0]
            return conn.execute("SELECT COUNT(*) FROM episodic").fetchone()[0]

    async def count(self, event_type: str | None = None) -> int:
        return await anyio.to_thread.run_sync(self.count_sync, event_type)

    def forget_concept_sync(self, concept_name: str) -> int:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT unified_id, metadata FROM episodic WHERE event_type = 'learned_knowledge'"
            ).fetchall()

            to_delete = []
            for row in rows:
                meta = json.loads(row["metadata"])
                if meta.get("concept") == concept_name:
                    to_delete.append(row["unified_id"])

            if not to_delete:
                return 0

            placeholders = ",".join("?" * len(to_delete))
            conn.execute(
                f"DELETE FROM episodic WHERE unified_id IN ({placeholders})", to_delete
            )
            conn.commit()

        self._collection.delete(ids=to_delete)
        return len(to_delete)

    async def forget_concept(self, concept_name: str) -> int:
        return await anyio.to_thread.run_sync(self.forget_concept_sync, concept_name)

    def prune_sync(
        self,
        now: datetime.datetime | None = None,
        threshold: float = 0.15,
        max_memories: int | None = None,
        force: bool = False,
    ) -> PruneStats:
        """Prune low-value memories using DMU scoring with safety guards.

        Safety: never deletes entries < 1 hour old or with emotion_intensity > 0.85.
        Hard cap: if still over max_memories, removes lowest-DMU non-protected entries.
        """
        if now is None:
            now = datetime.datetime.now()
        if max_memories is None:
            max_memories = 2500

        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT unified_id, timestamp, salience, repetitions, metadata FROM episodic"
            ).fetchall()

            if len(rows) <= max_memories and not force:
                return PruneStats(0, 0)

            # Pre-compute revision lineage per source_id so pruning never
            # deletes an active correction while keeping a superseded revision.
            parsed_rows: list[tuple[sqlite3.Row, dict[str, Any]]] = []
            revs_by_source: dict[str, set[int]] = {}
            max_rev_by_source: dict[str, int] = {}
            for row in rows:
                try:
                    meta = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else {}
                except (TypeError, json.JSONDecodeError):
                    meta = {}
                parsed_rows.append((row, meta))
                sid = meta.get("source_id")
                rev = meta.get("revision")
                if isinstance(sid, str) and sid and isinstance(rev, int) and not isinstance(rev, bool):
                    revs_by_source.setdefault(sid, set()).add(rev)
                    cur_max = max_rev_by_source.get(sid)
                    if cur_max is None or rev > cur_max:
                        max_rev_by_source[sid] = rev

            has_superseded_lineage = {sid for sid, revs in revs_by_source.items() if len(revs) > 1}

            to_delete = []
            scored = []  # (unified_id, dmu, protected, is_superseded)

            for row, meta in parsed_rows:
                ts = datetime.datetime.fromisoformat(row["timestamp"])
                t_hours = max(0, (now - ts).total_seconds() / 3600.0)
                salience = row["salience"]
                repetitions = row["repetitions"]

                e_score = float(
                    meta.get("emotion_intensity", meta.get("emotional", 0.5))
                )
                g_score = float(meta.get("importance", meta.get("goal", 0.5)))
                social = float(meta.get("social", 0.5))
                narrative = float(meta.get("narrative", 0.5))
                moral = float(meta.get("moral", 0.5))

                # Context (C) is 0 during background prune (no query alignment)
                dmu = self._calculate_dmu(
                    t_hours,
                    salience,
                    repetitions,
                    c_score=0.0,
                    e_score=e_score,
                    g_score=g_score,
                    social=social,
                    narrative=narrative,
                    moral=moral,
                )

                sid = meta.get("source_id")
                rev = meta.get("revision")
                has_rev = isinstance(sid, str) and sid in max_rev_by_source and isinstance(rev, int) and not isinstance(rev, bool)
                is_superseded = bool(has_rev and rev < max_rev_by_source[sid])
                is_active_correction = bool(has_rev and sid in has_superseded_lineage and rev == max_rev_by_source[sid])

                # Safety overrides: protect recent, high-emotion, and active
                # corrected revisions — but NEVER protect a superseded revision
                # over its active replacement.
                is_too_recent = t_hours < 1.0
                is_high_emotion = e_score > 0.85
                protected = (is_too_recent or is_high_emotion or is_active_correction) and not is_superseded

                if not protected and dmu < threshold:
                    to_delete.append(row["unified_id"])

                scored.append((row["unified_id"], dmu, protected, is_superseded))

            # Hard cap: if still over limit, remove superseded revisions first,
            # then lowest-scoring non-protected entries.
            remaining_after_threshold = len(rows) - len(to_delete)
            if remaining_after_threshold > max_memories:
                deletable = [
                    (uid, dmu, is_sup)
                    for uid, dmu, protected, is_sup in scored
                    if uid not in to_delete and not protected
                ]
                deletable.sort(key=lambda x: (0 if x[2] else 1, x[1]))
                needed = remaining_after_threshold - max_memories
                for uid, _, _ in deletable[:needed]:
                    to_delete.append(uid)

            if not to_delete:
                return PruneStats(0, 0)

            placeholders = ",".join("?" * len(to_delete))
            conn.execute(
                f"DELETE FROM episodic WHERE unified_id IN ({placeholders})", to_delete
            )
            conn.commit()

        self._collection.delete(ids=to_delete)
        self._log_prune_stats(len(to_delete), len(rows), len(rows) - len(to_delete))
        return PruneStats(chroma_deleted=len(to_delete), sqlite_deleted=len(to_delete))

    async def prune(
        self,
        now: datetime.datetime | None = None,
        threshold: float = 0.15,
        max_memories: int | None = None,
        force: bool = False,
    ) -> PruneStats:
        return await anyio.to_thread.run_sync(
            self.prune_sync, now, threshold, max_memories, force
        )

    def auto_prune_sync(self, turn_count: int = 0, force: bool = False) -> PruneStats:
        """Auto-prune based on turn count or time since last prune.

        Call this periodically (e.g. every consciousness cycle or N user turns).
        """
        from drift.core.config import (
            BACKGROUND_PRUNE_INTERVAL_SECONDS,
            MAX_MEMORIES,
            PRUNE_EVERY_N_TURNS,
            PRUNING_THRESHOLD,
        )

        should_prune = force

        # Turn-based trigger
        if turn_count > 0 and turn_count % PRUNE_EVERY_N_TURNS == 0:
            should_prune = True

        # Time-based trigger
        if not should_prune:
            last_prune = self.get_state_sync("last_prune_time")
            if last_prune is None:
                should_prune = True
            else:
                last = (
                    datetime.datetime.fromisoformat(last_prune)
                    if isinstance(last_prune, str)
                    else last_prune
                )
                elapsed = (datetime.datetime.now() - last).total_seconds()
                if elapsed >= BACKGROUND_PRUNE_INTERVAL_SECONDS:
                    should_prune = True

        if not should_prune:
            return PruneStats(0, 0)

        stats = self.prune_sync(threshold=PRUNING_THRESHOLD, max_memories=MAX_MEMORIES)
        if stats.sqlite_deleted > 0:
            self.set_state_sync("last_prune_time", datetime.datetime.now().isoformat())
        return stats

    async def auto_prune(self, turn_count: int = 0, force: bool = False) -> PruneStats:
        return await anyio.to_thread.run_sync(self.auto_prune_sync, turn_count, force)

    def _log_prune_stats(self, pruned: int, before: int, after: int):
        """Log pruning stats to JSONL for observability."""
        log_path = Path(self.chroma_path) / "prune_log.jsonl"
        entry = {
            "timestamp": datetime.datetime.now().isoformat(),
            "pruned": pruned,
            "before": before,
            "after": after,
        }
        try:
            from drift.core.jsonl_logger import HardenedJsonlLogger

            HardenedJsonlLogger(log_path).append(entry)
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )

    def get_state_sync(self, key: str, default: Any = None) -> Any:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT value, expires_at FROM state WHERE key = ?", (key,)
            ).fetchone()
            if row:
                val, exp = row
                if exp:
                    expires_at = datetime.datetime.fromisoformat(exp)
                    if datetime.datetime.now() > expires_at:
                        conn.execute("DELETE FROM state WHERE key = ?", (key,))
                        conn.commit()
                        return default
                return json.loads(val)
            return default

    async def get_state(self, key: str, default: Any = None) -> Any:
        return await anyio.to_thread.run_sync(self.get_state_sync, key, default)

    def set_state_sync(
        self, key: str, value: Any, ttl: datetime.timedelta | None = None
    ):
        expires_at = None
        if ttl:
            expires_at = (datetime.datetime.now() + ttl).isoformat()

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO state (key, value, expires_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, expires_at=excluded.expires_at",
                (key, json.dumps(value), expires_at),
            )
            conn.commit()

    async def set_state(
        self, key: str, value: Any, ttl: datetime.timedelta | None = None
    ):
        return await anyio.to_thread.run_sync(self.set_state_sync, key, value, ttl)
