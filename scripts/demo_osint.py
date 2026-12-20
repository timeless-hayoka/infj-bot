#!/usr/bin/env python3
"""End-to-end demo of DRIFT's scope-gated OSINT plugin suite.

Demonstrates:
  1. Fail-closed ScopeGate (out-of-scope override, suffix-spoof block, SSRF block)
  2. Repeatable playbooks (domain_passive_baseline, web_surface_triage, org_github_footprint)
  3. Evidence-backed Intel Memory with all 4 epistemic states:
     observed, conflicting, unknown, and retired (with supersession chain)
  4. Multi-hop entity correlation (org -> repo -> domain -> IP / cert / tech -> CVE)
  5. Sealed JSON + Markdown target dossier export with SHA256SUMS verification
  6. Subprocess restart survival of plugin factories and persisted intel

Usage:
  python3 scripts/demo_osint.py
  python3 scripts/demo_osint.py --out-dir /tmp/drift_osint_demo
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _section(title: str) -> None:
    bar = "=" * 72
    print(f"\n{bar}\n{title}\n{bar}")


def _make_demo_transports():
    """Deterministic offline transports for a zero-network, reproducible demo."""
    call_log: list[str] = []

    def demo_dns(domain: str) -> dict[str, list[str]]:
        call_log.append(f"DNS {domain}")
        if domain == "portal.acmecorp.example":
            return {
                "A": ["203.0.113.42"],
                "AAAA": ["2001:db8::42"],
                "MX": ["10 mail.acmecorp.example"],
                "TXT": ["v=spf1 include:_spf.acmecorp.example -all"],
            }
        return {}

    def demo_http(
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: int = 15,
    ) -> dict[str, Any]:
        call_log.append(f"HTTP {method} {url}")

        if "rdap.org/domain/" in url:
            return {
                "url": url,
                "status_code": 200,
                "headers": {"content-type": "application/rdap+json"},
                "body": json.dumps(
                    {
                        "handle": "DOM-ACME-2026",
                        "ldhName": "portal.acmecorp.example",
                        "events": [
                            {
                                "eventAction": "registration",
                                "eventDate": "2021-04-12T00:00:00Z",
                            },
                            {
                                "eventAction": "expiration",
                                "eventDate": "2029-04-12T00:00:00Z",
                            },
                        ],
                        "nameservers": [
                            {"ldhName": "ns1.acmecorp-dns.example"},
                            {"ldhName": "ns2.acmecorp-dns.example"},
                        ],
                        "entities": [
                            {
                                "roles": ["registrar"],
                                "vcardArray": [
                                    "vcard",
                                    [["fn", {}, "text", "Acme Domain Registry LLC"]],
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
                            "id": 4455661,
                            "issuer_name": "C=US, O=Let's Encrypt, CN=E5",
                            "not_after": "2027-06-15T23:59:59",
                            "name_value": (
                                "portal.acmecorp.example\n"
                                "api.portal.acmecorp.example\n"
                                "auth.portal.acmecorp.example"
                            ),
                        }
                    ]
                ),
            }

        if url.startswith("https://portal.acmecorp.example"):
            return {
                "url": url,
                "status_code": 200,
                "headers": {
                    "server": "nginx/1.25.3",
                    "cf-ray": "8c9012ab-IAD",
                    "strict-transport-security": "max-age=63072000; includeSubDomains",
                    "content-security-policy": "default-src 'self'",
                    "x-content-type-options": "nosniff",
                    "location": "https://untrusted-redirect.invalid/login",
                },
                "body": "",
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
                                    "summary": "Synthetic demo advisory: HTTP/3 request smuggling in nginx 1.25.x",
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

        if "api.osv.dev/v1/vulns/CVE-2026-99991" in url:
            return {"url": url, "status_code": 404, "headers": {}, "body": "{}"}

        if "api.github.com/orgs/acmecorp/repos" in url:
            return {
                "url": url,
                "status_code": 200,
                "headers": {"content-type": "application/json"},
                "body": json.dumps(
                    [
                        {
                            "full_name": "acmecorp/portal-api",
                            "language": "Python",
                            "default_branch": "main",
                            "homepage": "https://portal.acmecorp.example",
                            "archived": False,
                        },
                        {
                            "full_name": "acmecorp/marketing-sandbox",
                            "language": "TypeScript",
                            "default_branch": "main",
                            "homepage": "https://thirdparty-outofscope.invalid",
                            "archived": False,
                        },
                    ]
                ),
            }

        return {"url": url, "status_code": 404, "headers": {}, "body": "{}"}

    return demo_dns, demo_http, call_log


def run_demo(out_dir: Path) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    drift_root = out_dir / "drift_state"
    drift_root.mkdir(parents=True, exist_ok=True)
    os.environ["DRIFT_OS_ROOT"] = str(drift_root)

    from drift.core.plugins.osint import OSINTPlugin, ScopeGate, ScopeRule
    from drift.core.plugins.osint_playbooks import DossierBuilder, PlaybookRunner

    demo_dns, demo_http, call_log = _make_demo_transports()

    gate = ScopeGate(
        [
            ScopeRule("*.acmecorp.example", scope="in", scope_id="prog_acme"),
            ScopeRule("acmecorp.example", scope="in", scope_id="prog_acme"),
            ScopeRule("admin.acmecorp.example", scope="out", scope_id="prog_acme"),
            ScopeRule("203.0.113.0/24", scope="in", scope_id="prog_acme"),
            ScopeRule("github:acmecorp", scope="in", scope_id="prog_acme"),
        ]
    )
    plugin = OSINTPlugin(
        scope_gate=gate,
        http_fetcher=demo_http,
        dns_resolver=demo_dns,
    )
    runner = PlaybookRunner(plugin)
    dossiers = DossierBuilder(plugin)

    # ── Stage 1: Fail-Closed Scope Gate ──────────────────────────────
    _section("1 / FAIL-CLOSED SCOPE GATE & BOUNDARY ENFORCEMENT")
    checks = [
        ("portal.acmecorp.example", "host"),
        ("admin.acmecorp.example", "host"),
        ("evil-acmecorp.example", "host"),
        ("169.254.169.254", "host"),
        ("acmecorp/portal-api", "github"),
        ("otherorg/portal-api", "github"),
    ]
    for target, kind in checks:
        dec = plugin.check_scope(target, kind=kind)
        badge = "ALLOW" if dec.allowed else "DENY "
        print(f"  [{badge}] ({kind:6s}) {target:28s} -> {dec.reason}")

    blocked_run = runner.run("domain_passive_baseline", "admin.acmecorp.example")
    print(
        f"\n  Out-of-scope playbook check: status={blocked_run.status} | "
        f"transport_calls={len(call_log)} (zero network touches)"
    )

    # ── Stage 2: Repeatable Playbooks ────────────────────────────────
    _section("2 / REPEATABLE OSINT PLAYBOOKS (PASSIVE COLLECTION)")
    for pb_name, target in (
        ("domain_passive_baseline", "portal.acmecorp.example"),
        ("web_surface_triage", "portal.acmecorp.example"),
        ("org_github_footprint", "acmecorp"),
    ):
        res = runner.run(pb_name, target)
        print(
            f"\n  Playbook `{pb_name}` on `{target}` -> {res.status.upper()} (run_id={res.run_id})"
        )
        for step in res.steps:
            mark = "x" if step.ok else " "
            print(
                f"    [{mark}] {step.step_id:12s} | {step.status:13s} | {step.summary}"
            )

    # Query a synthetic CVE that returns 404 -> recorded as UNKNOWN, not absent
    cve_unk = plugin.collect_cve_advisories("CVE-2026-99991", scope_id="prog_acme")
    print(
        f"\n  Synthetic unrecorded CVE check (`CVE-2026-99991`): "
        f"status={cve_unk.status} (persisted as explicit UNKNOWN, not fabricated absence)"
    )

    # ── Stage 3: Four-State Epistemic Tracking ───────────────────────
    _section("3 / EPISTEMIC INTEGRITY: OBSERVED, CONFLICTING, RETIRED, UNKNOWN")

    # (a) Introduce an explicit supersession on registrar (retires old record cleanly)
    sup_art = plugin.memory.record_artifact(
        scope_id="prog_acme",
        collector="whois_rdap_refresh",
        target="portal.acmecorp.example",
        source="rdap_followup",
        payload={"registrar": "Acme Enterprise Registrar Corp"},
    )
    plugin.memory.record_fact(
        scope_id="prog_acme",
        entity_type="domain",
        entity_value="portal.acmecorp.example",
        attribute="registrar",
        value="Acme Enterprise Registrar Corp",
        source="rdap_followup",
        artifact_id=sup_art.artifact_id,
        supersede=True,
    )

    # (b) Introduce an unresolved conflict on http_server (different source, supersede=False)
    conf_art = plugin.memory.record_artifact(
        scope_id="prog_acme",
        collector="edge_probe",
        target="portal.acmecorp.example",
        source="secondary_edge_pop",
        payload={"http_server": "envoy/1.30.1"},
    )
    plugin.memory.record_fact(
        scope_id="prog_acme",
        entity_type="domain",
        entity_value="portal.acmecorp.example",
        attribute="http_server",
        value="envoy/1.30.1",
        source="secondary_edge_pop",
        artifact_id=conf_art.artifact_id,
        supersede=False,
    )

    # (c) Record an explicitly unverified attribute as UNKNOWN
    plugin.memory.record_unknown(
        scope_id="prog_acme",
        entity_type="domain",
        entity_value="portal.acmecorp.example",
        attribute="waf_ruleset_version",
        source="passive_headers",
        notes="No WAF version header exposed; value is unknown (not confirmed absent).",
    )

    print("  DRIFT compact prompt snippet (injected into cognitive context):")
    for line in plugin.format_prompt_snippet().splitlines():
        print(f"    {line}")

    print("\n  Citation-backed evidence block for `portal.acmecorp.example`:")
    for line in plugin.memory.format_evidence_block(
        "portal.acmecorp.example", scope_id="prog_acme", include_retired=True
    ).splitlines():
        print(f"    {line}")

    # ── Stage 4: Multi-Hop Entity Correlation ────────────────────────
    _section("4 / MULTI-HOP ENTITY CORRELATION GRAPH")
    corr = runner.correlator.correlate(
        "portal.acmecorp.example", scope_id="prog_acme", max_depth=3
    )
    print(
        f"  Correlated {corr['node_count']} entities across {corr['edge_count']} relations:"
    )
    for etype, vals in sorted(corr["entities_by_type"].items()):
        print(f"    - {etype:10s}: {', '.join(vals)}")

    # ── Stage 5: Sealed Target Dossier Export ────────────────────────
    _section("5 / SEALED TARGET DOSSIER EXPORT (JSON + MARKDOWN + SHA256SUMS)")
    dossier_dir = out_dir / "dossier"
    exported = dossiers.export_dossier(
        "portal.acmecorp.example", dossier_dir, scope_id="prog_acme"
    )
    for label, path in exported.items():
        print(f"  [{label:10s}] {path}")

    # Verify SHA256SUMS
    verified = 0
    for line in exported["sha256sums"].read_text(encoding="utf-8").splitlines():
        expected, fname = line.split("  ", 1)
        actual = hashlib.sha256((dossier_dir / fname).read_bytes()).hexdigest()
        assert actual == expected, f"Hash mismatch for {fname}"
        verified += 1
    print(f"  SHA256SUMS verified OK ({verified} files sealed).")

    # ── Stage 6: Subprocess Restart Survival Proof ───────────────────
    _section("6 / SUBPROCESS RESTART SURVIVAL PROOF")
    env = os.environ.copy()
    env["DRIFT_OS_ROOT"] = str(drift_root)
    env["PYTHONPATH"] = str(REPO_ROOT)
    probe = """
from drift.core.cognitive_architecture import CognitiveArchitecture, LoopStep
import drift.core.plugins.osint
import drift.core.plugins.osint_playbooks

arch = CognitiveArchitecture()
for name in ("osint", "osint_playbooks"):
    p = arch.get_plugin(name)
    assert p is not None and callable(p.instance_factory), f"Missing factory for {name}"
    step = LoopStep(plugin=p)
    assert step.run(None) is True, f"Cycle failed for {name}"
    print(f"  [RESTART OK] plugin={name:15s} factory={p.instance_factory.__name__} cycle=True")

osint_inst = arch.get_plugin("osint").instance
counts = osint_inst.memory.get_summary_counts(scope_id="prog_acme")
assert counts["observed"] > 0, f"Expected persisted observed facts, got {counts}"
assert counts["conflicting"] == 2, f"Expected 2 persisted conflicts, got {counts}"
assert counts["retired"] >= 1, f"Expected retired supersession history, got {counts}"
assert counts["unknown"] >= 1, f"Expected explicit unknown records, got {counts}"
assert counts["artifacts"] >= 5, f"Expected persisted artifacts, got {counts}"
print(f"  [PERSISTED ] counts={counts}")
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    print(proc.stdout.rstrip())
    return exported


def main() -> None:
    parser = argparse.ArgumentParser(
        description="DRIFT OSINT Plugin Suite End-to-End Demo"
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Directory for demo state and exported dossier (defaults to a fresh temp directory).",
    )
    args = parser.parse_args()
    out_dir = args.out_dir or Path(tempfile.mkdtemp(prefix="drift_osint_demo_"))
    run_demo(out_dir)


if __name__ == "__main__":
    main()
