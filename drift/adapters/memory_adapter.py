"""Read-only memory adapter with explicit runtime dependency binding."""

import logging
import re

logger = logging.getLogger(__name__)


class MemoryAdapter:
    """Bind existing runtime instances; never initialize a second memory store.

    shared_search must be a caller-authorized, scope-bound retrieval function.
    Unbound layers fail closed rather than searching another user's memory.
    """

    def __init__(self, working=None, semantic=None, shared_search=None):
        self.working = working
        self.semantic = semantic
        self.shared = shared_search

    @staticmethod
    def _layer(search):
        if search is None:
            return {"status": "unavailable", "records": []}
        try:
            return {"status": "ok", "records": list(search())}
        except Exception:  # noqa: BLE001
            logger.warning("Memory layer retrieval failed")
            return {"status": "error", "records": []}

    def _working_search(self, query, limit):
        words = set(re.findall(r"\w+", query.casefold()))
        matches = []
        for item in reversed(tuple(self.working.working_memory)):
            if isinstance(item, str):
                overlap = words.intersection(re.findall(r"\w+", item.casefold()))
                if overlap:
                    matches.append((len(overlap), item))
        matches.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in matches[:limit]]

    @staticmethod
    def search_records(memory, query, limit):
        """Return active records from an already authorized memory store."""
        manager = getattr(memory, "unified_manager", memory)
        for entry in manager.recall_sync(query, limit=limit):
            metadata = entry.metadata
            if any(metadata.get(key) for key in ("superseded", "revoked", "deleted")):
                continue
            yield {
                "id": entry.unified_id,
                "content": entry.event.content,
                "metadata": dict(metadata),
                "score": entry.score,
            }

    def query_all(self, text: str, limit: int = 5):
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text must be a nonempty string")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer between 1 and 100")
        query = text.strip()
        return {
            "working": self._layer(
                None
                if self.working is None
                else lambda: self._working_search(query, limit)
            ),
            "semantic": self._layer(
                None
                if self.semantic is None
                else lambda: self.search_records(self.semantic, query, limit)
            ),
            "shared": self._layer(
                None if self.shared is None else lambda: self.shared(query, limit)
            ),
        }


adapter = MemoryAdapter()
