"""Authoritative versions for explicitly recorded facts."""

import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from drift.config_adapter import DATA_DIR

EVIDENCE_DB = DATA_DIR / "current_evidence.sqlite3"


def record_fact(key: str, value: str, revision: int, source: str) -> None:
    url = urlsplit(source)
    if (
        not key.strip()
        or not value.strip()
        or not 1 <= revision <= 2**63 - 1
        or url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or any(char.isspace() for char in source)
    ):
        raise ValueError(
            "Provide a fact key, a value, a positive revision, and a source URL."
        )

    EVIDENCE_DB.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(EVIDENCE_DB)) as conn, conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS fact_evidence (
                id INTEGER PRIMARY KEY,
                fact_key TEXT NOT NULL,
                revision INTEGER NOT NULL,
                value TEXT NOT NULL,
                source TEXT NOT NULL,
                UNIQUE (fact_key, revision, value, source)
            )
        """)
        conn.execute(
            "INSERT INTO fact_evidence (fact_key, revision, value, source) "
            "VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (key.strip(), revision, value, source),
        )


def current_fact(key: str) -> dict:
    unknown = {"status": "unknown", "evidence": []}
    if not EVIDENCE_DB.is_file():
        return unknown

    uri = Path(EVIDENCE_DB).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("BEGIN")
        if not conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'fact_evidence'"
        ).fetchone():
            return unknown
        rows = conn.execute(
            "SELECT id, revision, value, source FROM fact_evidence "
            "WHERE fact_key = :key AND revision = ("
            "SELECT max(revision) FROM fact_evidence WHERE fact_key = :key) "
            "ORDER BY id",
            {"key": key.strip()},
        ).fetchall()

    if not rows:
        return unknown
    evidence = [
        {"id": record_id, "revision": revision, "source": source}
        for record_id, revision, _, source in rows
    ]
    values = {row[2] for row in rows}
    if len(values) != 1:
        return {
            "status": "unknown",
            "reason": "conflicting_current_evidence",
            "evidence": evidence,
        }
    return {"status": "current", "answer": rows[0][2], "evidence": evidence}
