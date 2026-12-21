"""Structured KnowledgeProvider for the ANCHOR / PHI//DRIFT knowledge corpus.

Loaded automatically by `core/anchor_context.py` (`resolve_anchor_repo_root()`)
to power `anchor_knowledge_list`, `anchor_knowledge_search`, `anchor_knowledge_get`,
and `anchor_knowledge_refs`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

WORD_RE = re.compile(r"[a-z0-9][a-z0-9_-]*", re.IGNORECASE)


@dataclass
class KnowledgeTopic:
    slug: str
    title: str
    path: str
    tags: list[str] = field(default_factory=list)
    subsystems: list[str] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "title": self.title,
            "path": self.path,
            "tags": list(self.tags),
            "subsystems": list(self.subsystems),
            "summary": self.summary,
        }


@dataclass
class KnowledgeHit:
    slug: str
    title: str
    score: float
    excerpt: str
    tags: list[str] = field(default_factory=list)
    subsystems: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "title": self.title,
            "score": round(self.score, 4),
            "excerpt": self.excerpt,
            "tags": list(self.tags),
            "subsystems": list(self.subsystems),
        }


class KnowledgeProvider:
    """Deterministic manifest-backed knowledge provider for INFJ-Bot / PHI//DRIFT."""

    def __init__(self, knowledge_dir: Path | str) -> None:
        self.root = Path(knowledge_dir).resolve()
        self.manifest_path = self.root / "manifest.json"
        self._topics: dict[str, KnowledgeTopic] = {}
        self._load_manifest()

    def _load_manifest(self) -> None:
        if not self.manifest_path.is_file():
            raise FileNotFoundError(f"Missing knowledge manifest: {self.manifest_path}")
        raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        entries = raw.get("topics") if isinstance(raw, dict) else raw
        self._topics.clear()
        for item in entries or []:
            topic = KnowledgeTopic(
                slug=str(item["slug"]).strip(),
                title=str(item.get("title") or item["slug"]).strip(),
                path=str(item["path"]).strip(),
                tags=[
                    str(t).strip() for t in (item.get("tags") or []) if str(t).strip()
                ],
                subsystems=[
                    str(s).strip()
                    for s in (item.get("subsystems") or [])
                    if str(s).strip()
                ],
                summary=str(item.get("summary") or "").strip(),
            )
            self._topics[topic.slug] = topic

    def list_topics(self) -> list[KnowledgeTopic]:
        return list(self._topics.values())

    def _resolve_doc_path(self, topic: KnowledgeTopic) -> Path:
        doc_path = (self.root / topic.path).resolve()
        if self.root not in doc_path.parents and doc_path != self.root:
            raise ValueError(f"Knowledge path escapes root: {topic.path}")
        return doc_path

    def get(self, slug: str) -> dict[str, Any]:
        key = slug.strip()
        if key not in self._topics:
            raise KeyError(f"Unknown knowledge topic: {key}")
        topic = self._topics[key]
        doc_path = self._resolve_doc_path(topic)
        if not doc_path.is_file():
            raise FileNotFoundError(f"Missing knowledge file: {doc_path}")
        return {
            "topic": topic.to_dict(),
            "content": doc_path.read_text(encoding="utf-8"),
        }

    def refs_for_subsystem(self, subsystem: str) -> list[KnowledgeTopic]:
        needle = subsystem.strip().lower()
        return [
            topic
            for topic in self._topics.values()
            if any(s.lower() == needle for s in topic.subsystems)
        ]

    def search(self, query: str, *, limit: int = 5) -> list[KnowledgeHit]:
        q = query.strip()
        if not q:
            return []
        q_lower = q.lower()
        terms = [t.lower() for t in WORD_RE.findall(q)]
        if not terms:
            return []

        hits: list[KnowledgeHit] = []
        for topic in self._topics.values():
            try:
                doc_path = self._resolve_doc_path(topic)
                content = (
                    doc_path.read_text(encoding="utf-8") if doc_path.is_file() else ""
                )
            except (OSError, ValueError):
                continue

            title_l = topic.title.lower()
            slug_l = topic.slug.lower()
            tags_l = " ".join(topic.tags).lower()
            subs_l = " ".join(topic.subsystems).lower()
            summary_l = topic.summary.lower()
            body_l = content.lower()

            score = 0.0
            if q_lower in title_l or q_lower == slug_l:
                score += 6.0
            if q_lower in body_l:
                score += 3.0
            for term in terms:
                if term in slug_l or term in title_l:
                    score += 2.5
                if term in tags_l or term in subs_l:
                    score += 2.0
                if term in summary_l:
                    score += 1.5
                if term in body_l:
                    score += min(2.0, 0.5 + 0.25 * body_l.count(term))

            if score > 0.0:
                excerpt = self._extract_excerpt(content, q_lower, terms)
                hits.append(
                    KnowledgeHit(
                        slug=topic.slug,
                        title=topic.title,
                        score=score,
                        excerpt=excerpt,
                        tags=topic.tags,
                        subsystems=topic.subsystems,
                    )
                )

        hits.sort(key=lambda h: (-h.score, h.slug))
        return hits[: max(1, min(limit, 20))]

    @staticmethod
    def _extract_excerpt(
        content: str, phrase: str, terms: list[str], width: int = 260
    ) -> str:
        lower = content.lower()
        idx = lower.find(phrase)
        if idx < 0:
            for term in terms:
                idx = lower.find(term)
                if idx >= 0:
                    break
        if idx < 0:
            return " ".join(content.split())[:width]
        start = max(0, idx - width // 3)
        snippet = content[start : start + width]
        return " ".join(snippet.split())
