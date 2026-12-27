"""Additional offline scope and evidence-store regression tests."""

import pytest

from drift.core.plugins.osint import ScopeGate, ScopeRule
from drift.core.plugins.osint_memory import OSINTIntelMemory


def test_scope_boundaries_and_audit_decisions():
    gate = ScopeGate(
        [
            ScopeRule("*.example.org", scope_id="one"),
            ScopeRule("private.example.org", scope="out", scope_id="one"),
            ScopeRule("github:acme", scope_id="one"),
            ScopeRule("github:acme/private", scope="out", scope_id="one"),
        ]
    )
    assert not gate.check_host("example.org").allowed
    assert gate.check_host("https://API.Example.Org./path").allowed
    assert not gate.check_host("private.example.org").allowed
    assert not gate.check_host("api.example.org.evil.test").allowed
    assert gate.check_github("https://github.com/ACME/Repo.git").allowed
    assert not gate.check_github("acme/private").allowed
    assert not gate.check_github("acme-other/repo").allowed
    assert not gate.check_github("acme/repo/extra").allowed
    assert [entry["allowed"] for entry in gate.get_audit_log()] == [
        False,
        True,
        False,
        False,
        True,
        False,
        False,
        False,
    ]


def test_cve_queries_require_an_authorized_scope_or_matching_rule():
    gate = ScopeGate(
        [
            ScopeRule("example.org", scope_id="one"),
            ScopeRule("cve:CVE-2024-1234", scope_id="one"),
        ]
    )
    assert gate.check_cve_query("CVE-2024-1234").allowed
    assert not gate.check_cve_query("CVE-2024-9999").allowed
    assert gate.check_cve_query("nginx", scope_id="one").allowed
    assert not gate.check_cve_query("nginx", scope_id="other").allowed
    assert not gate.check_cve_query(" ", scope_id="one").allowed


def test_fact_deduplication_multivalue_and_scope_isolation(tmp_path):
    db = tmp_path / "intel.db"
    memory = OSINTIntelMemory(db_path=db)
    fact = dict(
        scope_id="one",
        entity_type="domain",
        entity_value="APP.EXAMPLE.ORG",
        attribute="address",
        source="dns",
        multi_value=True,
    )
    first = memory.record_fact(**fact, value="192.0.2.1", confidence=2.0)
    duplicate = memory.record_fact(**fact, value="192.0.2.1", confidence=-1.0)
    second = memory.record_fact(**fact, value="192.0.2.2")
    other = memory.record_fact(**{**fact, "scope_id": "two"}, value="192.0.2.3")
    assert first.id == duplicate.id and duplicate.confidence == 0.0
    assert first.confidence == 1.0
    assert second.epistemic_status == other.epistemic_status == "observed"
    reopened = OSINTIntelMemory(db_path=db)
    assert {
        r.value
        for r in reopened.query_records(scope_id="one", entity_value="app.example.org")
    } == {"192.0.2.1", "192.0.2.2"}
    assert [r.value for r in reopened.query_records(scope_id="two")] == ["192.0.2.3"]
    with pytest.raises(ValueError, match="Unknown artifact_id"):
        reopened.record_fact(**fact, value="192.0.2.4", artifact_id="missing")


def test_graph_depth_and_scope_are_enforced(tmp_path):
    memory = OSINTIntelMemory(db_path=tmp_path / "intel.db")

    def link(scope, src_type, src, relation, dst_type, dst):
        return memory.link_entities(
            scope_id=scope,
            src_type=src_type,
            src_value=src,
            relation=relation,
            dst_type=dst_type,
            dst_value=dst,
            source="test",
        )

    link("one", "domain", "app.example.org", "resolves_to", "ip", "192.0.2.1")
    link("one", "ip", "192.0.2.1", "hosts_service", "service", "https")
    link("two", "domain", "app.example.org", "resolves_to", "ip", "192.0.2.2")
    shallow = memory.correlate_graph("APP.EXAMPLE.ORG", scope_id="one", max_depth=1)
    deep = memory.correlate_graph("app.example.org", scope_id="one", max_depth=2)
    assert {n["value"] for n in shallow["nodes"]} == {"app.example.org", "192.0.2.1"}
    assert {n["value"] for n in deep["nodes"]} == {
        "app.example.org",
        "192.0.2.1",
        "https",
    }
    assert len(deep["edges"]) == 2
    assert memory.correlate_graph("unknown", scope_id="one")["nodes"] == [
        {"type": "other", "value": "unknown"}
    ]
