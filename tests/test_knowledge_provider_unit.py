"""Offline tests for the manifest-backed knowledge provider."""

import json

import pytest

from ANCHOR.knowledge_provider import KnowledgeProvider


@pytest.fixture
def knowledge(tmp_path):
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "topics": [
                    {
                        "slug": "alpha",
                        "title": "Memory",
                        "path": "a.md",
                        "subsystems": ["RCCE"],
                        "tags": ["recall"],
                    },
                    {
                        "slug": "beta",
                        "title": "Other",
                        "path": "b.md",
                        "summary": "memory reference",
                    },
                    {
                        "slug": "escape",
                        "path": "../outside.md",
                        "title": "Memory secret",
                    },
                    {"slug": "missing", "path": "missing.md"},
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "a.md").write_text("A memory\nwith useful evidence.", encoding="utf-8")
    (tmp_path / "b.md").write_text("Other content.", encoding="utf-8")
    (tmp_path.parent / "outside.md").write_text("memory private", encoding="utf-8")
    return KnowledgeProvider(tmp_path)


def test_manifest_lookup_references_and_search(knowledge):
    assert knowledge.get(" alpha ")["content"] == "A memory\nwith useful evidence."
    assert [t.slug for t in knowledge.refs_for_subsystem(" rcce ")] == ["alpha"]
    hits = knowledge.search("MEMORY")
    assert [h.slug for h in hits] == ["alpha", "beta"]
    assert "memory with useful evidence" in hits[0].excerpt
    assert len(knowledge.search("memory", limit=1)) == 1
    assert knowledge.search("  ") == []
    assert knowledge.search("!!!") == []


def test_missing_or_escaping_documents_are_not_read(knowledge):
    with pytest.raises(KeyError):
        knowledge.get("unknown")
    with pytest.raises(FileNotFoundError):
        knowledge.get("missing")
    with pytest.raises(ValueError, match="escapes root"):
        knowledge.get("escape")
    assert all(hit.slug != "escape" for hit in knowledge.search("memory"))


def test_symlink_escape_and_missing_manifest(tmp_path):
    root = tmp_path / "knowledge"
    root.mkdir()
    with pytest.raises(FileNotFoundError, match="manifest"):
        KnowledgeProvider(root)
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    (root / "link.md").symlink_to(outside)
    (root / "manifest.json").write_text(
        json.dumps([{"slug": "link", "path": "link.md"}]), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="escapes root"):
        KnowledgeProvider(root).get("link")
