"""Cognitive plugin connecting the structured ANCHOR knowledge corpus to INFJ-Bot."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

logger = logging.getLogger("drift")


class AnchorKnowledgePlugin:
    """Exposes ANCHOR structured knowledge topics inside the CognitiveArchitecture loop."""

    def __init__(self) -> None:
        self.topic_count: int = 0
        self.last_checked: str = "never"
        self.last_titles: list[str] = []

    def _refresh(self) -> list[dict[str, Any]]:
        try:
            from drift.core.anchor_context import list_anchor_repo_knowledge
        except ImportError:
            from core.anchor_context import list_anchor_repo_knowledge

        topics = list_anchor_repo_knowledge()
        self.topic_count = len(topics)
        self.last_titles = [str(t.get("slug", "")) for t in topics[:6]]
        self.last_checked = datetime.now().isoformat()
        return topics

    def list_topics(self) -> list[dict[str, Any]]:
        return self._refresh()

    def search(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        try:
            from drift.core.anchor_context import search_anchor_repo_knowledge
        except ImportError:
            from core.anchor_context import search_anchor_repo_knowledge

        return search_anchor_repo_knowledge(query, limit=limit)

    def get_topic(self, slug: str) -> dict[str, Any] | None:
        try:
            from drift.core.anchor_context import get_anchor_repo_knowledge_topic
        except ImportError:
            from core.anchor_context import get_anchor_repo_knowledge_topic

        return get_anchor_repo_knowledge_topic(slug)

    def refs(self, subsystem: str) -> list[dict[str, Any]]:
        try:
            from drift.core.anchor_context import refs_anchor_repo_knowledge
        except ImportError:
            from core.anchor_context import refs_anchor_repo_knowledge

        return refs_anchor_repo_knowledge(subsystem)

    def cycle(self, context: Any) -> dict[str, Any]:
        del context
        topics = self._refresh()
        return {"ok": True, "topics": len(topics)}

    def format_prompt_snippet(self) -> str:
        if self.topic_count == 0:
            try:
                self._refresh()
            except (ImportError, OSError, RuntimeError):
                return ""
        if self.topic_count == 0:
            return ""
        preview = ", ".join(self.last_titles)
        return (
            f"[ANCHOR Knowledge Corpus] {self.topic_count} structured topics active "
            f"(e.g. {preview}). Use anchor_knowledge_search / anchor_knowledge_get for authoritative grounding."
        )


def _register() -> None:
    try:
        from drift.core.cognitive_architecture import (
            CognitiveArchitecture,
            CognitivePlugin,
        )
    except ImportError:
        from core.cognitive_architecture import CognitiveArchitecture, CognitivePlugin

    arch = CognitiveArchitecture()
    existing = arch.get_plugin("anchor_knowledge")
    if existing is not None:
        if not existing.is_instance_ready():
            existing.instance_factory = AnchorKnowledgePlugin
        return

    arch.register(
        CognitivePlugin(
            name="anchor_knowledge",
            description="Structured ANCHOR knowledge corpus (cognitive science, philosophy, PHI//DRIFT, verification, OSINT)",
            module_path="drift.core.plugins.anchor_knowledge",
            instance_factory=AnchorKnowledgePlugin,
            cycle_handler="cycle",
            cycle_frequency=5,
            cycle_condition="always",
            cycle_priority=45,
            prompt_formatter="format_prompt_snippet",
            prompt_priority=40,
            prompt_section="context",
            commands={
                "knowledge_list": "list_topics",
                "knowledge_search": "search",
                "knowledge_get": "get_topic",
                "knowledge_refs": "refs",
            },
        )
    )


_register()
