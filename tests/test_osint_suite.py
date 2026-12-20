"""Regression tests for DRIFT's OSINT plugin, evidence-backed intel memory,
repeatable playbooks, entity correlation, and dossier reporting.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from drift.core.cognitive_architecture import CognitiveArchitecture, LoopStep
from drift.core.plugins.osint import (
    OSINTPlugin,
    ScopeGate,
    ScopeRule,
)
from drift.core.plugins.osint_memory import EpistemicStatus, OSINTIntelMemory
from drift.core.plugins.osint_playbooks import (
    DossierBuilder,
    PlaybookRunner,
    list_playbooks,
)
from drift.core.plugins.target_manager import Target, TargetManager

# ── Helpers: Deterministic Offline Transports ───────────────────────


def _make_fake_transports():
    calls: list[dict[str, Any]] = []

    def fake_dns(domain: str) -> dict[str, list[str]]:
        calls.append({"kind": "dns", "target": domain})
        if domain == "empty.example.com":
            return {}
        if domain == "boom.example.com":
            raise RuntimeError("DNS resolver timeout")
        return {
            "A": ["203.0.113.10"],
            "AAAA": ["2001:db8::10"],
            "TXT": ["v=spf1 include:_spf.example.com ~all"],
        }

    def fake_http(
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: int = 15,
    ) -> dict[str, Any]:
        calls.append({"kind": "http", "method": method, "url": url})
        if "rdap.org/domain/" in url:
            return {
                "url": url,
                "status_code": 200,
                "headers": {"content-type": "application/rdap+json"},
                "body": json.dumps(
                    {
                        "handle": "DOM-EX-001",
                        "ldhName": "app.example.com",
                        "events": [
                            {
                                "eventAction": "registration",
                                "eventDate": "2020-01-15T00:00:00Z",
                            },
                            {
                                "eventAction": "expiration",
                                "eventDate": "2028-01-15T00:00:00Z",
                            },
                        ],
                        "nameservers": [
                            {"ldhName": "ns1.example-dns.net"},
                            {"ldhName": "ns2.example-dns.net"},
                        ],
                        "entities": [
                            {
                                "roles": ["registrar"],
                                "vcardArray": [
                                    "vcard",
                                    [["fn", {}, "text", "Example Registrar Inc."]],
                                ],
                            }
                        ],
                    }
                ),
            }
        if "crt.sh/" in url:
            return {
                "url": url,
                "status_code": 200,
                "headers": {"content-type": "application/json"},
                "body": json.dumps(
                    [
                        {
                            "id": 998877,
                            "issuer_name": "C=US, O=Let's Encrypt, CN=R10",
                            "not_after": "2027-03-01T00:00:00",
                            "name_value": "app.example.com\napi.app.example.com\n*.staging.app.example.com",
                        }
                    ]
                ),
            }
        if url.startswith("https://app.example.com"):
            return {
                "url": url,
                "status_code": 200,
                "headers": {
                    "server": "nginx/1.25.3",
                    "cf-ray": "abc123-IAD",
                    "strict-transport-security": "max-age=63072000; includeSubDomains",
                    "x-content-type-options": "nosniff",
                    "location": "https://evil-outside.net/phish",
                },
                "body": "",
            }
        if "api.osv.dev/v1/vulns/CVE-2026-99991" in url:
            return {"url": url, "status_code": 404, "headers": {}, "body": "{}"}
        if "api.osv.dev/v1/vulns/CVE-2024-12345" in url:
            return {
                "url": url,
                "status_code": 200,
                "headers": {"content-type": "application/json"},
                "body": json.dumps(
                    {
                        "id": "CVE-2024-12345",
                        "summary": "Synthetic test advisory for nginx HTTP/3 parser.",
                        "database_specific": {"severity": "HIGH"},
                    }
                ),
            }
        if "api.osv.dev/v1/query" in url:
            req_data = json.loads((body or b"{}").decode("utf-8"))
            pkg = (req_data.get("package") or {}).get("name", "")
            if pkg == "nginx":
                return {
                    "url": url,
                    "status_code": 200,
                    "headers": {"content-type": "application/json"},
                    "body": json.dumps(
                        {
                            "vulns": [
                                {
                                    "id": "CVE-2024-12345",
                                    "summary": "Synthetic nginx advisory.",
                                    "database_specific": {"severity": "HIGH"},
                                }
                            ]
                        }
                    ),
                }
            return {
                "url": url,
                "status_code": 200,
                "headers": {"content-type": "application/json"},
                "body": json.dumps({"vulns": []}),
            }
        if "api.github.com/orgs/acme/repos" in url:
            return {
                "url": url,
                "status_code": 200,
                "headers": {"content-type": "application/json"},
                "body": json.dumps(
                    [
                        {
                            "full_name": "acme/gateway",
                            "language": "Python",
                            "default_branch": "main",
                            "homepage": "https://app.example.com",
                            "archived": False,
                        },
                        {
                            "full_name": "acme/unscoped-demo",
                            "language": "Go",
                            "default_branch": "main",
                            "homepage": "https://outside.invalid",
                            "archived": False,
                        },
                    ]
                ),
            }
        return {"url": url, "status_code": 404, "headers": {}, "body": "{}"}

    return fake_dns, fake_http, calls


def _build_scoped_plugin(tmp_path: Path):
    fake_dns, fake_http, calls = _make_fake_transports()
    gate = ScopeGate(
        [
            ScopeRule("*.example.com", scope="in", scope_id="prog_example"),
            ScopeRule("example.com", scope="in", scope_id="prog_example"),
            ScopeRule("admin.example.com", scope="out", scope_id="prog_example"),
            ScopeRule("203.0.113.0/24", scope="in", scope_id="prog_example"),
            ScopeRule("github:acme", scope="in", scope_id="prog_example"),
            ScopeRule("github:acme/secret-out", scope="out", scope_id="prog_example"),
        ]
    )
    plugin = OSINTPlugin(
        db_path=tmp_path / "osint_intel.db",
        scope_gate=gate,
        http_fetcher=fake_http,
        dns_resolver=fake_dns,
    )
    return plugin, calls


# ── 1. ScopeGate Fail-Closed & Boundary Enforcement ─────────────────


def test_scope_gate_fail_closed_when_empty():
    gate = ScopeGate()
    assert gate.check_host("example.com").allowed is False
    assert gate.check_host("203.0.113.10").allowed is False
    assert gate.check_github("acme/repo").allowed is False
    assert gate.check_cve_query("CVE-2024-12345", scope_id="any").allowed is False


def test_scope_gate_subdomain_boundary_and_out_of_scope_precedence():
    gate = ScopeGate(
        [
            ScopeRule("*.example.com", scope="in", scope_id="bounty1"),
            ScopeRule("admin.example.com", scope="out", scope_id="bounty1"),
        ]
    )
    assert gate.check_host("api.example.com").allowed is True
    assert gate.check_host("https://sub.api.example.com/v1").allowed is True
    # Suffix-spoofing MUST NOT match *.example.com
    assert gate.check_host("evil-example.com").allowed is False
    assert gate.check_host("notexample.com").allowed is False
    # Out-of-scope MUST override wildcard in-scope
    denied = gate.check_host("admin.example.com")
    assert denied.allowed is False
    assert "out-of-scope" in denied.reason.lower()


def test_scope_gate_ip_cidr_and_ssrf_blocking():
    gate = ScopeGate(
        [
            ScopeRule("203.0.113.0/24", scope="in", scope_id="net1"),
            ScopeRule("*.internal", scope="in", scope_id="net1"),
        ]
    )
    assert gate.check_host("203.0.113.42").allowed is True
    assert gate.check_host("203.0.114.42").allowed is False
    assert gate.check_host("127.0.0.1").allowed is False
    assert gate.check_host("169.254.169.254").allowed is False


def test_scope_gate_github_and_target_manager_import(tmp_path):
    tm = TargetManager(db_path=tmp_path / "targets.db")
    tm.add(Target(program_id="bc-1", asset="*.target.org", scope="in"))
    tm.add(Target(program_id="bc-1", asset="prod-db.target.org", scope="out"))

    gate = ScopeGate.from_target_manager(tm)
    assert gate.check_host("api.target.org").allowed is True
    assert gate.check_host("prod-db.target.org").allowed is False
    assert gate.check_host("evil-target.org").allowed is False

    gate.add_rule(ScopeRule("github:acme", scope="in", scope_id="bc-1"))
    gate.add_rule(ScopeRule("github:acme/private", scope="out", scope_id="bc-1"))
    assert gate.check_github("https://github.com/acme/gateway").allowed is True
    assert gate.check_github("acme/private").allowed is False
    assert gate.check_github("otherorg/gateway").allowed is False


# ── 2. Evidence-Backed Intel Memory & Epistemic States ──────────────


def test_intel_memory_epistemic_states_supersession_and_conflict_resolution(tmp_path):
    mem = OSINTIntelMemory(db_path=tmp_path / "intel.db")
    art1 = mem.record_artifact(
        scope_id="prog1",
        collector="http_headers",
        target="app.example.com",
        source="https://app.example.com",
        payload={"server": "nginx/1.24"},
    )
    art2 = mem.record_artifact(
        scope_id="prog1",
        collector="http_headers",
        target="app.example.com",
        source="https://app.example.com",
        payload={"server": "caddy/2.8"},
    )
    art3 = mem.record_artifact(
        scope_id="prog1",
        collector="http_headers",
        target="app.example.com",
        source="https://app.example.com",
        payload={"server": "envoy/1.30"},
    )

    # 1. Start with explicit UNKNOWN
    unk = mem.record_unknown(
        scope_id="prog1",
        entity_type="domain",
        entity_value="app.example.com",
        attribute="http_server",
        source="initial_probe",
    )
    assert unk.epistemic_status == EpistemicStatus.UNKNOWN.value

    # 2. First real observation retires the UNKNOWN placeholder
    obs1 = mem.record_fact(
        scope_id="prog1",
        entity_type="domain",
        entity_value="app.example.com",
        attribute="http_server",
        value="nginx/1.24",
        source="probe_a",
        artifact_id=art1.artifact_id,
    )
    assert obs1.epistemic_status == EpistemicStatus.OBSERVED.value
    assert obs1.artifact_sha256 == art1.sha256

    # 3. Conflicting observation (supersede=False) marks BOTH conflicting
    obs2 = mem.record_fact(
        scope_id="prog1",
        entity_type="domain",
        entity_value="app.example.com",
        attribute="http_server",
        value="caddy/2.8",
        source="probe_b",
        artifact_id=art2.artifact_id,
        supersede=False,
    )
    assert obs2.epistemic_status == EpistemicStatus.CONFLICTING.value
    bundle = mem.query_entity("app.example.com", scope_id="prog1")
    assert bundle["counts"]["conflicting"] == 2
    assert bundle["counts"]["unknown"] == 0
    assert bundle["counts"]["retired"] == 1  # retired unknown placeholder

    # 4. Resolve conflict explicitly -> winner observed, loser retired with superseded_by
    resolved = mem.resolve_conflict(obs2.id, reason="confirmed via direct TLS capture")
    assert resolved.epistemic_status == EpistemicStatus.OBSERVED.value
    bundle = mem.query_entity("app.example.com", scope_id="prog1")
    assert bundle["counts"]["conflicting"] == 0
    assert bundle["counts"]["observed"] == 1
    assert bundle["facts"]["observed"][0]["value"] == "caddy/2.8"

    # 5. Supersession (supersede=True) retires caddy/2.8 and sets superseded_by
    obs3 = mem.record_fact(
        scope_id="prog1",
        entity_type="domain",
        entity_value="app.example.com",
        attribute="http_server",
        value="envoy/1.30",
        source="probe_c",
        artifact_id=art3.artifact_id,
        supersede=True,
    )
    assert obs3.epistemic_status == EpistemicStatus.OBSERVED.value
    retired = mem.query_records(
        scope_id="prog1", entity_value="app.example.com", status="retired"
    )
    assert any(r.id == obs2.id and r.superseded_by == obs3.id for r in retired)

    # Evidence block cites artifact IDs
    ev_block = mem.format_evidence_block(
        "app.example.com", scope_id="prog1", include_retired=True
    )
    assert "[OBSERVED]" in ev_block
    assert art3.artifact_id in ev_block
    assert "[RETIRED]" in ev_block


# ── 3. Passive Collectors & Explicit Result Contracts ───────────────


def test_collectors_scope_gating_and_explicit_results(tmp_path):
    plugin, calls = _build_scoped_plugin(tmp_path)

    # Blocked out-of-scope target makes ZERO transport calls
    blocked = plugin.collect_dns("admin.example.com")
    assert blocked.ok is False
    assert blocked.status == "blocked_scope"
    assert len(calls) == 0

    # Authorized DNS collector records facts + domain -> ip edges
    dns_res = plugin.collect_dns("app.example.com")
    assert dns_res.ok is True
    assert dns_res.status == "ok"
    assert dns_res.facts_recorded == 3
    assert dns_res.relations_recorded == 2
    assert dns_res.artifact_id is not None

    # Empty DNS result records explicit UNKNOWN (no_data), never fabricated absence
    empty_res = plugin.collect_dns("empty.example.com")
    assert empty_res.ok is True
    assert empty_res.status == "no_data"
    unk_recs = plugin.memory.query_records(
        entity_value="empty.example.com", status="unknown"
    )
    assert len(unk_recs) == 1

    # Collector exception returns explicit error result (never None)
    err_res = plugin.collect_dns("boom.example.com")
    assert err_res.ok is False
    assert err_res.status == "error"
    assert "DNS resolver timeout" in (err_res.error or "")

    # HTTP headers detects tech AND flags out-of-scope redirect
    hdr_res = plugin.collect_http_headers("app.example.com")
    assert hdr_res.ok is True
    assert "nginx" in hdr_res.data["detected_tech"]
    assert "cloudflare" in hdr_res.data["detected_tech"]
    assert hdr_res.data["redirect_in_scope"] is False

    # CVE 404 records explicit UNKNOWN instead of claiming non-existence
    cve_missing = plugin.collect_cve_advisories(
        "CVE-2026-99991", scope_id="prog_example"
    )
    assert cve_missing.ok is True
    assert cve_missing.status == "no_data"
    assert (
        len(
            plugin.memory.query_records(entity_value="CVE-2026-99991", status="unknown")
        )
        == 1
    )

    # CVE hit records severity & summary
    cve_hit = plugin.collect_cve_advisories("CVE-2024-12345", scope_id="prog_example")
    assert cve_hit.ok is True
    assert cve_hit.facts_recorded == 2

    # GitHub recon cross-links in-scope homepage only (ignores outside.invalid)
    gh_res = plugin.collect_github_recon("acme")
    assert gh_res.ok is True
    rels = plugin.memory.get_relations(
        scope_id="prog_example", entity_value="acme/gateway"
    )
    assert any(
        r.relation == "references_domain" and r.dst_value == "app.example.com"
        for r in rels
    )
    unscoped_rels = plugin.memory.get_relations(
        scope_id="prog_example", entity_value="acme/unscoped-demo"
    )
    assert not any(r.relation == "references_domain" for r in unscoped_rels)


# ── 4. Repeatable Playbooks, Correlation & Sealed Dossiers ──────────


def test_playbook_fail_closed_halts_immediately_on_out_of_scope(tmp_path):
    plugin, calls = _build_scoped_plugin(tmp_path)
    runner = PlaybookRunner(plugin)

    run = runner.run("domain_passive_baseline", "admin.example.com")
    assert run.ok is False
    assert run.status == "blocked_scope"
    assert run.steps[0].status == "blocked_scope"
    assert all(step.status == "skipped" for step in run.steps[1:])
    assert len(calls) == 0  # Zero network or resolver calls made


def test_playbooks_correlation_and_dossier_export_end_to_end(tmp_path):
    plugin, _ = _build_scoped_plugin(tmp_path)
    runner = PlaybookRunner(plugin)
    dossiers = DossierBuilder(plugin)

    assert len(list_playbooks()) >= 4

    # Run baseline + web triage + github footprint on interconnected targets
    r1 = runner.run("domain_passive_baseline", "app.example.com")
    assert r1.ok is True
    assert r1.status == "completed"

    r2 = runner.run("web_surface_triage", "app.example.com")
    assert r2.ok is True
    assert r2.status == "completed"

    r3 = runner.run("org_github_footprint", "acme")
    assert r3.ok is True

    # Introduce one deliberate epistemic conflict so dossier surfaces it
    art = plugin.memory.record_artifact(
        scope_id="prog_example",
        collector="manual_verify",
        target="app.example.com",
        source="secondary_probe",
        payload={"http_server": "envoy/1.30"},
    )
    plugin.memory.record_fact(
        scope_id="prog_example",
        entity_type="domain",
        entity_value="app.example.com",
        attribute="http_server",
        value="envoy/1.30",
        source="secondary_probe",
        artifact_id=art.artifact_id,
        supersede=False,
    )

    # Correlate across domains -> IPs -> certs -> techs -> CVEs -> repos
    dossier_json = dossiers.build_json(
        "app.example.com", scope_id="prog_example", max_depth=3
    )
    by_type = dossier_json["correlation_graph"]["entities_by_type"]
    assert "domain" in by_type and "app.example.com" in by_type["domain"]
    assert "ip" in by_type and "203.0.113.10" in by_type["ip"]
    assert "cert" in by_type and "crtsh:998877" in by_type["cert"]
    assert "subdomain" in by_type and "api.app.example.com" in by_type["subdomain"]
    assert "tech" in by_type and "nginx" in by_type["tech"]
    assert "cve" in by_type and "CVE-2024-12345" in by_type["cve"]
    assert "repo" in by_type and "acme/gateway" in by_type["repo"]
    assert dossier_json["epistemic_summary"]["conflicting"] == 2
    assert len(dossier_json["artifacts"]) >= 5
    assert len(dossier_json["playbook_runs"]) == 2

    # Markdown dossier contains all required sections and citations
    md = dossiers.build_markdown("app.example.com", scope_id="prog_example")
    assert "# OSINT Target Dossier: `app.example.com`" in md
    assert "## Epistemic Integrity Summary" in md
    assert "## Unresolved Conflicts" in md
    assert "[CONFLICT #" in md
    assert "## Entity Correlation Map" in md
    assert "## Playbook Checklist Audit Trail" in md
    assert "## Evidence Artifact Manifest" in md

    # Export and verify SHA256SUMS integrity seal
    exported = dossiers.export_dossier(
        "app.example.com", tmp_path / "dossier_out", scope_id="prog_example"
    )
    assert exported["json"].is_file()
    assert exported["markdown"].is_file()
    assert exported["sha256sums"].is_file()

    for line in exported["sha256sums"].read_text(encoding="utf-8").splitlines():
        expected_hash, filename = line.split("  ", 1)
        actual_hash = hashlib.sha256(
            (exported["sha256sums"].parent / filename).read_bytes()
        ).hexdigest()
        assert actual_hash == expected_hash


# ── 5. DRIFT CognitiveArchitecture Lifecycle & Restart Survival ─────


def test_osint_plugin_prompt_budget_and_loopstep_execution(tmp_path):
    plugin, _ = _build_scoped_plugin(tmp_path)
    # Empty memory -> zero prompt token overhead
    assert plugin.format_prompt_snippet() == ""

    # After recording intel -> concise snippet with counts
    plugin.collect_dns("app.example.com")
    snippet = plugin.format_prompt_snippet()
    assert "OSINT INTEL STATUS:" in snippet
    assert "observed=3" in snippet

    # LoopStep execution returns explicit True via CognitivePlugin.run_cycle
    CognitiveArchitecture.reset_instance()
    arch = CognitiveArchitecture(db_path=tmp_path / "arch.db")
    try:
        from drift.core.cognitive_architecture import CognitivePlugin

        cp = CognitivePlugin(
            name="osint_test",
            description="OSINT execution check",
            module_path="drift.core.plugins.osint",
            instance=plugin,
            cycle_handler="cycle",
            prompt_formatter="format_prompt_snippet",
        )
        arch.register(cp)
        step = LoopStep(plugin=cp)
        assert step.run(None) is True
        assert plugin.last_cycle_ok is True
    finally:
        CognitiveArchitecture.reset_instance()


@pytest.mark.parametrize(
    "module,name",
    [
        ("drift.core.plugins.osint", "osint"),
        ("drift.core.plugins.osint_playbooks", "osint_playbooks"),
    ],
)
def test_osint_plugins_survive_fresh_subprocess_restart(tmp_path, module, name):
    """Matches test_plugin_restart.py: factory must be restored across fresh processes."""
    env = os.environ.copy()
    env["DRIFT_OS_ROOT"] = str(tmp_path)

    probe = f"""
import importlib
from drift.core.cognitive_architecture import CognitiveArchitecture, LoopStep

importlib.import_module({module!r})

arch = CognitiveArchitecture()
plugin = arch.get_plugin({name!r})

assert plugin is not None, "Registration missing"
assert callable(plugin.instance_factory), "Factory missing"
step = LoopStep(plugin=plugin)
assert step.instance is not None, "Instance failed to construct from factory"
assert step.run(None) is True, "LoopStep cycle execution did not return True"
"""

    for phase in ("initial registration", "restart"):
        result = subprocess.run(
            [sys.executable, "-c", probe],
            check=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, f"{phase}: {result.stdout}\n{result.stderr}"
