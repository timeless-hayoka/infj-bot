"""Evidence-backed OSINT Intel Memory for DRIFT.

Stores target intelligence with explicit provenance (source, timestamp, scope,
and SHA-256 artifact digest) and four-state epistemic tracking:
  - observed: supported by at least one active evidence artifact
  - retired: superseded by newer evidence or explicitly retired (kept in history)
  - unknown: queried or tracked attribute with no supporting evidence
  - conflicting: multiple active observed claims disagree across sources/runs

Also stores typed entity-correlation edges (domains -> IPs -> certs -> repos -> CVEs)
and playbook execution records so DRIFT cites real artifacts instead of guessing.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from collections import deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from drift.core.config import DATA_DIR

OSINT_INTEL_DB = DATA_DIR / "osint_intel.db"


class EpistemicStatus(str, Enum):
    """Explicit epistemic states for OSINT intelligence records."""

    OBSERVED = "observed"
    RETIRED = "retired"
    UNKNOWN = "unknown"
    CONFLICTING = "conflicting"


VALID_ENTITY_TYPES = frozenset(
    {
        "domain",
        "subdomain",
        "ip",
        "cidr",
        "cert",
        "repo",
        "org",
        "service",
        "cve",
        "url",
        "tech",
        "other",
    }
)

VALID_RELATIONS = frozenset(
    {
        "resolves_to",
        "subdomain_of",
        "covered_by_cert",
        "hosts_service",
        "runs_tech",
        "affected_by_cve",
        "owns_repo",
        "references_domain",
        "references_repo",
        "registered_by",
        "in_cidr",
        "related_to",
    }
)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _normalize_entity(entity_type: str, entity_value: str) -> tuple[str, str]:
    etype = (entity_type or "other").strip().lower()
    if etype not in VALID_ENTITY_TYPES:
        raise ValueError(f"Unsupported entity_type: {entity_type!r}")
    val = (entity_value or "").strip()
    if not val:
        raise ValueError("entity_value must be non-empty")
    if etype in {"domain", "subdomain", "ip", "cidr", "org", "repo"}:
        val = val.lower()
    elif etype == "cve":
        val = val.upper()
    return etype, val


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, ensure_ascii=True, default=str)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class EvidenceArtifact:
    artifact_id: str
    scope_id: str
    collector: str
    target: str
    source: str
    sha256: str
    captured_at: str
    raw_payload: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class IntelRecord:
    id: int
    scope_id: str
    entity_type: str
    entity_value: str
    attribute: str
    value: str | None
    epistemic_status: str
    source: str
    artifact_id: str | None
    artifact_sha256: str | None
    confidence: float
    observed_at: str
    recorded_at: str
    superseded_by: int | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EntityRelation:
    id: int
    scope_id: str
    src_type: str
    src_value: str
    relation: str
    dst_type: str
    dst_value: str
    source: str
    artifact_id: str | None
    observed_at: str
    epistemic_status: str = EpistemicStatus.OBSERVED.value

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class OSINTIntelMemory:
    """SQLite-backed evidence store and entity correlation graph for OSINT."""

    def __init__(self, db_path: Path | None = None):
        self.db_path = Path(db_path) if db_path is not None else OSINT_INTEL_DB
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS evidence_artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    collector TEXT NOT NULL,
                    target TEXT NOT NULL,
                    source TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    raw_payload TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS intel_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_id TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    entity_value TEXT NOT NULL,
                    attribute TEXT NOT NULL,
                    value TEXT,
                    epistemic_status TEXT NOT NULL,
                    source TEXT NOT NULL,
                    artifact_id TEXT,
                    artifact_sha256 TEXT,
                    confidence REAL NOT NULL DEFAULT 1.0,
                    observed_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    superseded_by INTEGER,
                    notes TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY (artifact_id) REFERENCES evidence_artifacts(artifact_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS entity_relations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_id TEXT NOT NULL,
                    src_type TEXT NOT NULL,
                    src_value TEXT NOT NULL,
                    relation TEXT NOT NULL,
                    dst_type TEXT NOT NULL,
                    dst_value TEXT NOT NULL,
                    source TEXT NOT NULL,
                    artifact_id TEXT,
                    observed_at TEXT NOT NULL,
                    epistemic_status TEXT NOT NULL DEFAULT 'observed',
                    UNIQUE(scope_id, src_type, src_value, relation, dst_type, dst_value, source)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS playbook_runs (
                    run_id TEXT PRIMARY KEY,
                    playbook_name TEXT NOT NULL,
                    target TEXT NOT NULL,
                    scope_id TEXT,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL,
                    steps_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scope_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_id TEXT NOT NULL,
                    pattern TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    rule_type TEXT NOT NULL DEFAULT 'auto',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    UNIQUE(scope_id, pattern, scope, rule_type)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_intel_entity ON intel_records(scope_id, entity_type, entity_value)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_intel_attr ON intel_records(scope_id, entity_value, attribute, epistemic_status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_rel_src ON entity_relations(scope_id, src_value)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_rel_dst ON entity_relations(scope_id, dst_value)"
            )

    # ── Artifact Provenance ─────────────────────────────────────────

    def record_artifact(
        self,
        *,
        scope_id: str,
        collector: str,
        target: str,
        source: str,
        payload: Any,
        captured_at: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> EvidenceArtifact:
        """Persist raw collector output with a deterministic SHA-256 digest."""
        if not scope_id or not scope_id.strip():
            raise ValueError("scope_id is required for evidence artifacts")
        raw_text = payload if isinstance(payload, str) else _canonical_json(payload)
        digest = _sha256_text(raw_text)
        ts = captured_at or _utc_now()
        artifact_id = f"art_{digest[:12]}_{secrets.token_hex(3)}"
        meta = metadata or {}

        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO evidence_artifacts (
                    artifact_id, scope_id, collector, target, source,
                    sha256, captured_at, raw_payload, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact_id,
                    scope_id.strip(),
                    collector.strip(),
                    target.strip().lower(),
                    source.strip(),
                    digest,
                    ts,
                    raw_text,
                    _canonical_json(meta),
                ),
            )
        return EvidenceArtifact(
            artifact_id=artifact_id,
            scope_id=scope_id.strip(),
            collector=collector.strip(),
            target=target.strip().lower(),
            source=source.strip(),
            sha256=digest,
            captured_at=ts,
            raw_payload=raw_text,
            metadata=meta,
        )

    def get_artifact(self, artifact_id: str) -> EvidenceArtifact | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM evidence_artifacts WHERE artifact_id = ?",
                (artifact_id,),
            ).fetchone()
        if row is None:
            return None
        return EvidenceArtifact(
            artifact_id=row["artifact_id"],
            scope_id=row["scope_id"],
            collector=row["collector"],
            target=row["target"],
            source=row["source"],
            sha256=row["sha256"],
            captured_at=row["captured_at"],
            raw_payload=row["raw_payload"],
            metadata=json.loads(row["metadata_json"] or "{}"),
        )

    def list_artifacts(
        self,
        *,
        scope_id: str | None = None,
        target: str | None = None,
    ) -> list[EvidenceArtifact]:
        query = "SELECT * FROM evidence_artifacts WHERE 1=1"
        params: list[Any] = []
        if scope_id:
            query += " AND scope_id = ?"
            params.append(scope_id.strip())
        if target:
            query += " AND target = ?"
            params.append(target.strip().lower())
        query += " ORDER BY captured_at DESC, artifact_id DESC"
        with self._conn() as conn:
            rows = conn.execute(query, params).fetchall()
        return [
            EvidenceArtifact(
                artifact_id=r["artifact_id"],
                scope_id=r["scope_id"],
                collector=r["collector"],
                target=r["target"],
                source=r["source"],
                sha256=r["sha256"],
                captured_at=r["captured_at"],
                raw_payload=r["raw_payload"],
                metadata=json.loads(r["metadata_json"] or "{}"),
            )
            for r in rows
        ]

    # ── Epistemic Fact Storage ──────────────────────────────────────

    def _row_to_record(self, row: sqlite3.Row) -> IntelRecord:
        return IntelRecord(
            id=row["id"],
            scope_id=row["scope_id"],
            entity_type=row["entity_type"],
            entity_value=row["entity_value"],
            attribute=row["attribute"],
            value=row["value"],
            epistemic_status=row["epistemic_status"],
            source=row["source"],
            artifact_id=row["artifact_id"],
            artifact_sha256=row["artifact_sha256"],
            confidence=row["confidence"],
            observed_at=row["observed_at"],
            recorded_at=row["recorded_at"],
            superseded_by=row["superseded_by"],
            notes=row["notes"] or "",
        )

    def record_fact(
        self,
        *,
        scope_id: str,
        entity_type: str,
        entity_value: str,
        attribute: str,
        value: str,
        source: str,
        artifact_id: str | None = None,
        observed_at: str | None = None,
        confidence: float = 1.0,
        supersede: bool = False,
        multi_value: bool = False,
        notes: str = "",
    ) -> IntelRecord:
        """Record an observed intelligence fact with automatic supersession or conflict detection.

        - If an identical active observation exists for the same key and value, updates
          its timestamp/artifact without duplicating.
        - If a different active observation exists for a single-valued attribute:
            * supersede=True retires prior active rows and links `superseded_by`.
            * supersede=False marks BOTH existing and new rows as `conflicting`.
        - If `multi_value=True` (e.g., multiple A records or SANs), distinct values coexist
          as `observed` without marking conflict.
        - Any prior `unknown` placeholder for this attribute is retired once real evidence arrives.
        """
        if not scope_id or not scope_id.strip():
            raise ValueError("scope_id is required")
        if not attribute or not attribute.strip():
            raise ValueError("attribute is required")
        if value is None or not str(value).strip():
            raise ValueError(
                "observed fact value must be non-empty; use record_unknown for missing data"
            )
        if not source or not source.strip():
            raise ValueError("source is required for observed facts")

        etype, evalue = _normalize_entity(entity_type, entity_value)
        attr = attribute.strip().lower()
        val = str(value).strip()
        src = source.strip()
        scope = scope_id.strip()
        now = _utc_now()
        obs_ts = observed_at or now
        conf = max(0.0, min(1.0, float(confidence)))

        artifact_sha: str | None = None
        if artifact_id:
            art = self.get_artifact(artifact_id)
            if art is None:
                raise ValueError(f"Unknown artifact_id: {artifact_id!r}")
            artifact_sha = art.sha256

        with self._conn() as conn:
            active_rows = conn.execute(
                """
                SELECT * FROM intel_records
                WHERE scope_id = ? AND entity_type = ? AND entity_value = ?
                  AND attribute = ? AND epistemic_status IN ('observed', 'conflicting')
                ORDER BY id ASC
                """,
                (scope, etype, evalue, attr),
            ).fetchall()

            # Check for exact duplicate active observation (same value + source)
            for row in active_rows:
                if row["value"] == val and row["source"] == src:
                    conn.execute(
                        """
                        UPDATE intel_records
                        SET observed_at = ?, artifact_id = COALESCE(?, artifact_id),
                            artifact_sha256 = COALESCE(?, artifact_sha256),
                            confidence = ?, notes = CASE WHEN ? != '' THEN ? ELSE notes END
                        WHERE id = ?
                        """,
                        (
                            obs_ts,
                            artifact_id,
                            artifact_sha,
                            conf,
                            notes,
                            notes,
                            row["id"],
                        ),
                    )
                    updated = conn.execute(
                        "SELECT * FROM intel_records WHERE id = ?", (row["id"],)
                    ).fetchone()
                    return self._row_to_record(updated)

            # Determine epistemic status against existing active values
            distinct_existing = {
                r["value"] for r in active_rows if r["value"] is not None
            }
            new_status = EpistemicStatus.OBSERVED.value
            retire_ids: list[int] = []
            conflict_ids: list[int] = []

            if distinct_existing and val not in distinct_existing and not multi_value:
                if supersede:
                    retire_ids = [r["id"] for r in active_rows]
                else:
                    new_status = EpistemicStatus.CONFLICTING.value
                    conflict_ids = [r["id"] for r in active_rows]

            cur = conn.execute(
                """
                INSERT INTO intel_records (
                    scope_id, entity_type, entity_value, attribute, value,
                    epistemic_status, source, artifact_id, artifact_sha256,
                    confidence, observed_at, recorded_at, superseded_by, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    scope,
                    etype,
                    evalue,
                    attr,
                    val,
                    new_status,
                    src,
                    artifact_id,
                    artifact_sha,
                    conf,
                    obs_ts,
                    now,
                    notes,
                ),
            )
            new_id = int(cur.lastrowid)

            if retire_ids:
                placeholders = ",".join("?" for _ in retire_ids)
                conn.execute(
                    f"""
                    UPDATE intel_records
                    SET epistemic_status = ?, superseded_by = ?
                    WHERE id IN ({placeholders})
                    """,
                    [EpistemicStatus.RETIRED.value, new_id, *retire_ids],
                )

            if conflict_ids:
                placeholders = ",".join("?" for _ in conflict_ids)
                conn.execute(
                    f"""
                    UPDATE intel_records
                    SET epistemic_status = ?
                    WHERE id IN ({placeholders})
                    """,
                    [EpistemicStatus.CONFLICTING.value, *conflict_ids],
                )

            # Retire any prior `unknown` placeholder now that real evidence exists
            conn.execute(
                """
                UPDATE intel_records
                SET epistemic_status = ?, superseded_by = ?
                WHERE scope_id = ? AND entity_type = ? AND entity_value = ?
                  AND attribute = ? AND epistemic_status = 'unknown'
                """,
                (EpistemicStatus.RETIRED.value, new_id, scope, etype, evalue, attr),
            )

            created = conn.execute(
                "SELECT * FROM intel_records WHERE id = ?", (new_id,)
            ).fetchone()
        return self._row_to_record(created)

    def record_unknown(
        self,
        *,
        scope_id: str,
        entity_type: str,
        entity_value: str,
        attribute: str,
        source: str,
        artifact_id: str | None = None,
        observed_at: str | None = None,
        notes: str = "No evidence returned by collector; value is unknown (not confirmed absent).",
    ) -> IntelRecord:
        """Explicitly record that an attribute is UNKNOWN (distinct from confirmed absence)."""
        etype, evalue = _normalize_entity(entity_type, entity_value)
        attr = attribute.strip().lower()
        scope = scope_id.strip()
        now = _utc_now()
        obs_ts = observed_at or now
        artifact_sha: str | None = None
        if artifact_id:
            art = self.get_artifact(artifact_id)
            if art is None:
                raise ValueError(f"Unknown artifact_id: {artifact_id!r}")
            artifact_sha = art.sha256

        with self._conn() as conn:
            # Do not overwrite active observed/conflicting facts with unknown
            existing_unknown = conn.execute(
                """
                SELECT * FROM intel_records
                WHERE scope_id = ? AND entity_type = ? AND entity_value = ?
                  AND attribute = ? AND epistemic_status = 'unknown' AND source = ?
                LIMIT 1
                """,
                (scope, etype, evalue, attr, source.strip()),
            ).fetchone()
            if existing_unknown is not None:
                conn.execute(
                    "UPDATE intel_records SET observed_at = ?, notes = ? WHERE id = ?",
                    (obs_ts, notes, existing_unknown["id"]),
                )
                row = conn.execute(
                    "SELECT * FROM intel_records WHERE id = ?",
                    (existing_unknown["id"],),
                ).fetchone()
                return self._row_to_record(row)

            cur = conn.execute(
                """
                INSERT INTO intel_records (
                    scope_id, entity_type, entity_value, attribute, value,
                    epistemic_status, source, artifact_id, artifact_sha256,
                    confidence, observed_at, recorded_at, superseded_by, notes
                ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, 0.0, ?, ?, NULL, ?)
                """,
                (
                    scope,
                    etype,
                    evalue,
                    attr,
                    EpistemicStatus.UNKNOWN.value,
                    source.strip(),
                    artifact_id,
                    artifact_sha,
                    obs_ts,
                    now,
                    notes,
                ),
            )
            row = conn.execute(
                "SELECT * FROM intel_records WHERE id = ?", (int(cur.lastrowid),)
            ).fetchone()
        return self._row_to_record(row)

    def retire_fact(self, record_id: int, reason: str = "") -> bool:
        """Explicitly retire an active observation without deleting audit history."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT id, notes FROM intel_records WHERE id = ?", (record_id,)
            ).fetchone()
            if row is None:
                return False
            updated_notes = (
                f"{row['notes']} | retired: {reason}".strip(" |")
                if reason
                else row["notes"]
            )
            conn.execute(
                "UPDATE intel_records SET epistemic_status = ?, notes = ? WHERE id = ?",
                (EpistemicStatus.RETIRED.value, updated_notes, record_id),
            )
        return True

    def resolve_conflict(
        self,
        winning_record_id: int,
        reason: str = "manual verification",
    ) -> IntelRecord:
        """Promote one conflicting record to `observed` and retire competing claims."""
        with self._conn() as conn:
            winner = conn.execute(
                "SELECT * FROM intel_records WHERE id = ?", (winning_record_id,)
            ).fetchone()
            if winner is None:
                raise ValueError(f"Record {winning_record_id} not found")
            if winner["epistemic_status"] != EpistemicStatus.CONFLICTING.value:
                raise ValueError(
                    f"Record {winning_record_id} is '{winner['epistemic_status']}', not 'conflicting'"
                )

            win_notes = (
                f"{winner['notes']} | conflict resolved: {reason}".strip(" |")
                if reason
                else winner["notes"]
            )
            conn.execute(
                "UPDATE intel_records SET epistemic_status = ?, notes = ? WHERE id = ?",
                (EpistemicStatus.OBSERVED.value, win_notes, winning_record_id),
            )
            conn.execute(
                """
                UPDATE intel_records
                SET epistemic_status = ?, superseded_by = ?,
                    notes = CASE WHEN notes = '' THEN ? ELSE notes || ' | ' || ? END
                WHERE scope_id = ? AND entity_type = ? AND entity_value = ?
                  AND attribute = ? AND epistemic_status = 'conflicting' AND id != ?
                """,
                (
                    EpistemicStatus.RETIRED.value,
                    winning_record_id,
                    f"superseded in conflict resolution: {reason}",
                    f"superseded in conflict resolution: {reason}",
                    winner["scope_id"],
                    winner["entity_type"],
                    winner["entity_value"],
                    winner["attribute"],
                    winning_record_id,
                ),
            )
            refreshed = conn.execute(
                "SELECT * FROM intel_records WHERE id = ?", (winning_record_id,)
            ).fetchone()
        return self._row_to_record(refreshed)

    # ── Entity Correlation Graph ────────────────────────────────────

    def link_entities(
        self,
        *,
        scope_id: str,
        src_type: str,
        src_value: str,
        relation: str,
        dst_type: str,
        dst_value: str,
        source: str,
        artifact_id: str | None = None,
        observed_at: str | None = None,
    ) -> EntityRelation:
        """Store a directed entity correlation edge backed by an artifact."""
        if relation not in VALID_RELATIONS:
            raise ValueError(f"Unsupported relation: {relation!r}")
        st, sv = _normalize_entity(src_type, src_value)
        dt, dv = _normalize_entity(dst_type, dst_value)
        scope = scope_id.strip()
        obs_ts = observed_at or _utc_now()

        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO entity_relations (
                    scope_id, src_type, src_value, relation, dst_type, dst_value,
                    source, artifact_id, observed_at, epistemic_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'observed')
                ON CONFLICT(scope_id, src_type, src_value, relation, dst_type, dst_value, source)
                DO UPDATE SET
                    observed_at = excluded.observed_at,
                    artifact_id = COALESCE(excluded.artifact_id, entity_relations.artifact_id),
                    epistemic_status = 'observed'
                """,
                (scope, st, sv, relation, dt, dv, source.strip(), artifact_id, obs_ts),
            )
            row = conn.execute(
                """
                SELECT * FROM entity_relations
                WHERE scope_id = ? AND src_type = ? AND src_value = ?
                  AND relation = ? AND dst_type = ? AND dst_value = ? AND source = ?
                """,
                (scope, st, sv, relation, dt, dv, source.strip()),
            ).fetchone()
        return EntityRelation(
            id=row["id"],
            scope_id=row["scope_id"],
            src_type=row["src_type"],
            src_value=row["src_value"],
            relation=row["relation"],
            dst_type=row["dst_type"],
            dst_value=row["dst_value"],
            source=row["source"],
            artifact_id=row["artifact_id"],
            observed_at=row["observed_at"],
            epistemic_status=row["epistemic_status"],
        )

    def get_relations(
        self,
        *,
        scope_id: str | None = None,
        entity_value: str | None = None,
    ) -> list[EntityRelation]:
        query = "SELECT * FROM entity_relations WHERE 1=1"
        params: list[Any] = []
        if scope_id:
            query += " AND scope_id = ?"
            params.append(scope_id.strip())
        if entity_value:
            norm = entity_value.strip().lower()
            query += " AND (LOWER(src_value) = ? OR LOWER(dst_value) = ?)"
            params.extend([norm, norm])
        query += " ORDER BY observed_at DESC, id DESC"
        with self._conn() as conn:
            rows = conn.execute(query, params).fetchall()
        return [
            EntityRelation(
                id=r["id"],
                scope_id=r["scope_id"],
                src_type=r["src_type"],
                src_value=r["src_value"],
                relation=r["relation"],
                dst_type=r["dst_type"],
                dst_value=r["dst_value"],
                source=r["source"],
                artifact_id=r["artifact_id"],
                observed_at=r["observed_at"],
                epistemic_status=r["epistemic_status"],
            )
            for r in rows
        ]

    def correlate_graph(
        self,
        seed_value: str,
        *,
        scope_id: str | None = None,
        max_depth: int = 3,
    ) -> dict[str, Any]:
        """BFS traversal correlating domains -> IPs -> certs -> services -> CVEs -> repos."""
        seed = seed_value.strip().lower()
        visited: set[str] = {seed}
        queue: deque[tuple[str, int]] = deque([(seed, 0)])
        nodes: dict[str, dict[str, Any]] = {}
        edges: list[dict[str, Any]] = []
        seen_edge_ids: set[int] = set()

        while queue:
            current, depth = queue.popleft()
            if depth >= max_depth:
                continue
            rels = self.get_relations(scope_id=scope_id, entity_value=current)
            for rel in rels:
                if rel.id in seen_edge_ids:
                    continue
                seen_edge_ids.add(rel.id)
                edges.append(rel.to_dict())
                nodes.setdefault(
                    rel.src_value.lower(),
                    {"type": rel.src_type, "value": rel.src_value},
                )
                nodes.setdefault(
                    rel.dst_value.lower(),
                    {"type": rel.dst_type, "value": rel.dst_value},
                )
                for neighbor in (rel.src_value.lower(), rel.dst_value.lower()):
                    if neighbor not in visited:
                        visited.add(neighbor)
                        queue.append((neighbor, depth + 1))

        # Ensure seed appears in nodes even if no edges yet
        if seed not in nodes:
            recs = self.query_records(entity_value=seed, scope_id=scope_id)
            seed_type = recs[0].entity_type if recs else "other"
            nodes[seed] = {"type": seed_type, "value": seed_value.strip()}

        return {
            "seed": seed_value.strip(),
            "scope_id": scope_id,
            "max_depth": max_depth,
            "nodes": sorted(nodes.values(), key=lambda n: (n["type"], n["value"])),
            "edges": edges,
        }

    # ── Queries & Evidence Rendering ────────────────────────────────

    def query_records(
        self,
        *,
        scope_id: str | None = None,
        entity_type: str | None = None,
        entity_value: str | None = None,
        attribute: str | None = None,
        status: str | None = None,
    ) -> list[IntelRecord]:
        query = "SELECT * FROM intel_records WHERE 1=1"
        params: list[Any] = []
        if scope_id:
            query += " AND scope_id = ?"
            params.append(scope_id.strip())
        if entity_type:
            query += " AND entity_type = ?"
            params.append(entity_type.strip().lower())
        if entity_value:
            query += " AND LOWER(entity_value) = ?"
            params.append(entity_value.strip().lower())
        if attribute:
            query += " AND attribute = ?"
            params.append(attribute.strip().lower())
        if status:
            query += " AND epistemic_status = ?"
            params.append(status.strip().lower())
        query += " ORDER BY observed_at DESC, id DESC"
        with self._conn() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_record(r) for r in rows]

    def query_entity(
        self,
        entity_value: str,
        *,
        scope_id: str | None = None,
    ) -> dict[str, Any]:
        """Return all intel grouped by epistemic status plus direct relations."""
        records = self.query_records(scope_id=scope_id, entity_value=entity_value)
        grouped: dict[str, list[dict[str, Any]]] = {
            EpistemicStatus.OBSERVED.value: [],
            EpistemicStatus.CONFLICTING.value: [],
            EpistemicStatus.RETIRED.value: [],
            EpistemicStatus.UNKNOWN.value: [],
        }
        for rec in records:
            grouped.setdefault(rec.epistemic_status, []).append(rec.to_dict())

        relations = [
            r.to_dict()
            for r in self.get_relations(scope_id=scope_id, entity_value=entity_value)
        ]
        return {
            "entity": entity_value.strip(),
            "scope_id": scope_id,
            "counts": {k: len(v) for k, v in grouped.items()},
            "facts": grouped,
            "relations": relations,
        }

    def get_summary_counts(self, scope_id: str | None = None) -> dict[str, int]:
        where = "WHERE scope_id = ?" if scope_id else ""
        params = (scope_id.strip(),) if scope_id else ()
        with self._conn() as conn:
            status_rows = conn.execute(
                f"SELECT epistemic_status, COUNT(*) AS cnt FROM intel_records {where} GROUP BY epistemic_status",
                params,
            ).fetchall()
            art_cnt = conn.execute(
                f"SELECT COUNT(*) FROM evidence_artifacts {where}", params
            ).fetchone()[0]
            rel_cnt = conn.execute(
                f"SELECT COUNT(*) FROM entity_relations {where}", params
            ).fetchone()[0]
        counts = {
            "observed": 0,
            "conflicting": 0,
            "retired": 0,
            "unknown": 0,
            "artifacts": int(art_cnt),
            "relations": int(rel_cnt),
        }
        for row in status_rows:
            counts[row["epistemic_status"]] = int(row["cnt"])
        return counts

    def record_playbook_run(
        self,
        *,
        run_id: str,
        playbook_name: str,
        target: str,
        scope_id: str | None,
        status: str,
        started_at: str,
        completed_at: str,
        steps: list[dict[str, Any]],
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO playbook_runs (
                    run_id, playbook_name, target, scope_id, status,
                    started_at, completed_at, steps_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    playbook_name,
                    target.strip().lower(),
                    scope_id,
                    status,
                    started_at,
                    completed_at,
                    _canonical_json(steps),
                ),
            )

    def list_playbook_runs(
        self,
        *,
        target: str | None = None,
        scope_id: str | None = None,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM playbook_runs WHERE 1=1"
        params: list[Any] = []
        if target:
            query += " AND target = ?"
            params.append(target.strip().lower())
        if scope_id:
            query += " AND scope_id = ?"
            params.append(scope_id.strip())
        query += " ORDER BY started_at DESC"
        with self._conn() as conn:
            rows = conn.execute(query, params).fetchall()
        return [
            {
                "run_id": r["run_id"],
                "playbook_name": r["playbook_name"],
                "target": r["target"],
                "scope_id": r["scope_id"],
                "status": r["status"],
                "started_at": r["started_at"],
                "completed_at": r["completed_at"],
                "steps": json.loads(r["steps_json"] or "[]"),
            }
            for r in rows
        ]

    def format_evidence_block(
        self,
        entity_value: str,
        *,
        scope_id: str | None = None,
        include_retired: bool = False,
    ) -> str:
        """Render concise, citation-backed evidence block for DRIFT reasoning."""
        bundle = self.query_entity(entity_value, scope_id=scope_id)
        facts = bundle["facts"]
        lines = [f"OSINT EVIDENCE ({bundle['entity']}):"]
        any_item = False

        for rec in facts["observed"]:
            any_item = True
            cite = rec["artifact_id"] or rec["source"]
            lines.append(
                f"  [OBSERVED] {rec['attribute']} = {rec['value']} "
                f"(source={rec['source']}, artifact={cite}, at={rec['observed_at']})"
            )

        for rec in facts["conflicting"]:
            any_item = True
            cite = rec["artifact_id"] or rec["source"]
            lines.append(
                f"  [CONFLICT] {rec['attribute']} = {rec['value']} "
                f"(id={rec['id']}, source={rec['source']}, artifact={cite}, at={rec['observed_at']})"
            )

        for rec in facts["unknown"]:
            any_item = True
            lines.append(
                f"  [UNKNOWN] {rec['attribute']} (source={rec['source']}, at={rec['observed_at']})"
            )

        if include_retired:
            for rec in facts["retired"]:
                any_item = True
                lines.append(
                    f"  [RETIRED] {rec['attribute']} = {rec['value']} "
                    f"(superseded_by={rec['superseded_by']}, at={rec['observed_at']})"
                )

        if not any_item:
            lines.append(
                "  [UNKNOWN] No verified OSINT artifacts recorded for this entity."
            )

        return "\n".join(lines)

    # ── Persisted Scope Rules ───────────────────────────────────────

    def add_scope_rule(
        self,
        *,
        pattern: str,
        scope: str = "in",
        scope_id: str = "default",
        rule_type: str = "auto",
        notes: str = "",
    ) -> dict[str, Any]:
        """Persist an authorization scope rule across CLI/process restarts."""
        if scope not in {"in", "out"}:
            raise ValueError(f"scope must be 'in' or 'out', got {scope!r}")
        pat = (pattern or "").strip()
        if not pat:
            raise ValueError("pattern must be non-empty")
        sid = (scope_id or "default").strip()
        rtype = (rule_type or "auto").strip().lower()
        now = _utc_now()

        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO scope_rules (scope_id, pattern, scope, rule_type, notes, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_id, pattern, scope, rule_type)
                DO UPDATE SET notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE scope_rules.notes END
                """,
                (sid, pat, scope, rtype, notes, now),
            )
            row = conn.execute(
                """
                SELECT * FROM scope_rules
                WHERE scope_id = ? AND pattern = ? AND scope = ? AND rule_type = ?
                """,
                (sid, pat, scope, rtype),
            ).fetchone()
        return dict(row)

    def list_scope_rules(self, scope_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM scope_rules WHERE 1=1"
        params: list[Any] = []
        if scope_id:
            query += " AND scope_id = ?"
            params.append(scope_id.strip())
        query += " ORDER BY id ASC"
        with self._conn() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def remove_scope_rule(self, rule_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM scope_rules WHERE id = ?", (int(rule_id),))
        return cur.rowcount > 0
