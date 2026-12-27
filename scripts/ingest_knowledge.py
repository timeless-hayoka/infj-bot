#!/usr/bin/env python3
"""Ingest and index the ANCHOR structured knowledge corpus for INFJ-Bot (PHI//DRIFT).

Features:
  1. Verifies ANCHOR/knowledge/manifest.json via core.anchor_context.
  2. Chunks every Markdown topic by section and indexes into a SQLite FTS5 database
     (stdlib-only, works offline everywhere).
  3. Optionally syncs markdown files to an AnchorVault knowledge directory (--sync-vault)
     and ingests into ChromaDB DocumentStore when chromadb is installed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def chunk_markdown(content: str, slug: str, title: str) -> list[dict[str, str]]:
    """Split a Markdown knowledge document into heading-scoped retrieval chunks."""
    sections = re.split(r"(?m)^(?=##\s+)", content.strip())
    chunks: list[dict[str, str]] = []
    for idx, sec in enumerate(sections):
        text = sec.strip()
        if not text:
            continue
        first_line = text.splitlines()[0].lstrip("#").strip()
        chunks.append(
            {
                "chunk_id": f"{slug}::chunk_{idx}",
                "slug": slug,
                "title": title,
                "heading": first_line[:160],
                "content": text,
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            }
        )
    return chunks


def index_into_sqlite_fts(
    db_path: Path, topics_payload: list[dict[str, Any]]
) -> dict[str, int]:
    """Create/update a deterministic SQLite + FTS5 knowledge index."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    total_chunks = 0
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS knowledge_topics (
                slug TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                tags_json TEXT NOT NULL,
                subsystems_json TEXT NOT NULL,
                summary TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                chunk_count INTEGER NOT NULL,
                indexed_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS knowledge_chunks (
                chunk_id TEXT PRIMARY KEY,
                slug TEXT NOT NULL,
                heading TEXT NOT NULL,
                content TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                FOREIGN KEY (slug) REFERENCES knowledge_topics(slug)
            )
            """
        )
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
                chunk_id UNINDEXED,
                slug,
                title,
                heading,
                tags,
                content
            )
            """
        )
        conn.execute("DELETE FROM knowledge_chunks")
        conn.execute("DELETE FROM knowledge_fts")
        conn.execute("DELETE FROM knowledge_topics")

        now = datetime.now(UTC).isoformat()
        for entry in topics_payload:
            topic = entry["topic"]
            content = entry["content"]
            chunks = chunk_markdown(content, topic["slug"], topic["title"])
            total_chunks += len(chunks)
            conn.execute(
                """
                INSERT OR REPLACE INTO knowledge_topics (
                    slug, title, tags_json, subsystems_json, summary,
                    content_sha256, chunk_count, indexed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    topic["slug"],
                    topic["title"],
                    json.dumps(topic.get("tags") or []),
                    json.dumps(topic.get("subsystems") or []),
                    topic.get("summary") or "",
                    hashlib.sha256(content.encode("utf-8")).hexdigest(),
                    len(chunks),
                    now,
                ),
            )
            tags_str = " ".join(topic.get("tags") or [])
            for ch in chunks:
                conn.execute(
                    """
                    INSERT INTO knowledge_chunks (chunk_id, slug, heading, content, sha256)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        ch["chunk_id"],
                        ch["slug"],
                        ch["heading"],
                        ch["content"],
                        ch["sha256"],
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO knowledge_fts (chunk_id, slug, title, heading, tags, content)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ch["chunk_id"],
                        ch["slug"],
                        ch["title"],
                        ch["heading"],
                        tags_str,
                        ch["content"],
                    ),
                )
        conn.commit()
    return {"topics": len(topics_payload), "chunks": total_chunks}


def ingest_all(
    *,
    anchor_root: Path | None = None,
    sqlite_index_path: Path | None = None,
    sync_vault_dir: Path | None = None,
    ingest_chroma: bool = False,
) -> dict[str, Any]:
    root = (anchor_root or (REPO_ROOT / "ANCHOR")).resolve()
    knowledge_dir = root / "knowledge"
    provider_file = root / "knowledge_provider.py"
    if not (knowledge_dir / "manifest.json").is_file() or not provider_file.is_file():
        raise FileNotFoundError(f"ANCHOR knowledge corpus not found under {root}")

    # Load directly through KnowledgeProvider
    import importlib.util

    spec = importlib.util.spec_from_file_location("anchor_kp", provider_file)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load {provider_file}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["anchor_kp"] = mod
    spec.loader.exec_module(mod)

    provider = mod.KnowledgeProvider(knowledge_dir)
    topics = provider.list_topics()
    payloads = [provider.get(t.slug) for t in topics]

    db_path = sqlite_index_path or (knowledge_dir / "knowledge_index.db")
    fts_stats = index_into_sqlite_fts(db_path, payloads)

    vault_copied = 0
    if sync_vault_dir is not None:
        sync_vault_dir.mkdir(parents=True, exist_ok=True)
        for entry in payloads:
            src = knowledge_dir / entry["topic"]["path"]
            if src.is_file():
                shutil.copy2(src, sync_vault_dir / src.name)
                vault_copied += 1

    chroma_status = "not_requested"
    chroma_chunks = 0
    if ingest_chroma:
        try:
            from core.plugins.documents import DocumentStore

            store = DocumentStore()
            for entry in payloads:
                src = knowledge_dir / entry["topic"]["path"]
                tags = list(entry["topic"].get("tags") or []) + ["anchor_corpus"]
                chroma_chunks += int(store.ingest(str(src), tags=tags) or 0)
            chroma_status = "verified"
        except ModuleNotFoundError as exc:
            chroma_status = f"blocked_missing_dep:{exc.name}"
        except (OSError, RuntimeError) as exc:
            chroma_status = f"failed:{exc}"

    # Run built-in search & subsystem-ref smoke queries
    smoke_queries = [
        ("Global Workspace", "consciousness_and_cognition"),
        ("Somatic Marker", "affective_neuroscience_and_attachment"),
        ("AMWC", "memory_reliability_and_amwc"),
        ("Seed-and-Kill", "systems_verification_and_anchor"),
        ("ScopeGate", "osint_and_defensive_recon"),
        ("Non-Manipulation", "drift_genesis_and_principles"),
    ]
    smoke_results = []
    for query, expected_slug in smoke_queries:
        hits = [h.to_dict() for h in provider.search(query, limit=3)]
        top_slug = hits[0]["slug"] if hits else None
        smoke_results.append(
            {
                "query": query,
                "expected_slug": expected_slug,
                "top_slug": top_slug,
                "passed": top_slug == expected_slug,
            }
        )

    return {
        "anchor_root": str(root),
        "sqlite_index": str(db_path),
        "topics_indexed": fts_stats["topics"],
        "chunks_indexed": fts_stats["chunks"],
        "vault_files_synced": vault_copied,
        "chroma_status": chroma_status,
        "chroma_chunks": chroma_chunks,
        "smoke_passed": all(r["passed"] for r in smoke_results),
        "smoke_results": smoke_results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Index and ingest the ANCHOR knowledge corpus into INFJ-Bot."
    )
    parser.add_argument(
        "--anchor-root", default="", help="Path to ANCHOR root directory."
    )
    parser.add_argument(
        "--sqlite-index", default="", help="Output path for SQLite FTS5 index."
    )
    parser.add_argument(
        "--sync-vault",
        default="",
        help="Optional AnchorVault knowledge directory (e.g. ~/.drift_os/AnchorVault/knowledge).",
    )
    parser.add_argument(
        "--chroma",
        action="store_true",
        help="Also ingest all markdown files into ChromaDB DocumentStore.",
    )
    parser.add_argument("--json", action="store_true", help="Print JSON summary.")
    args = parser.parse_args(argv)

    summary = ingest_all(
        anchor_root=Path(args.anchor_root) if args.anchor_root else None,
        sqlite_index_path=Path(args.sqlite_index) if args.sqlite_index else None,
        sync_vault_dir=Path(args.sync_vault).expanduser() if args.sync_vault else None,
        ingest_chroma=args.chroma,
    )
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(f"ANCHOR Root    : {summary['anchor_root']}")
        print(f"SQLite FTS5 DB : {summary['sqlite_index']}")
        print(f"Topics Indexed : {summary['topics_indexed']}")
        print(f"Chunks Indexed : {summary['chunks_indexed']}")
        print(f"Vault Synced   : {summary['vault_files_synced']} files")
        print(
            f"Chroma Status  : {summary['chroma_status']} ({summary['chroma_chunks']} chunks)"
        )
        print(f"Recall Smoke   : {'PASS' if summary['smoke_passed'] else 'FAIL'}")
    chroma_ok = (not args.chroma) or (summary["chroma_status"] == "verified")
    return 0 if (summary["smoke_passed"] and chroma_ok) else 1


if __name__ == "__main__":
    sys.exit(main())
