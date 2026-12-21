"""Repeatable OSINT Research Playbooks, Entity Correlation & Dossier Reporting.

Builds on OSINTPlugin and OSINTIntelMemory to give DRIFT:
  - Repeatable, scope-gated OSINT checklists (PlaybookRunner)
  - Multi-hop entity correlation (domains -> IPs -> certs -> techs -> CVEs -> repos)
  - Structured JSON & Markdown target dossiers with full SHA-256 artifact citations
    and explicit epistemic sections (Observed, Conflicting, Unknown, Retired)
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from drift.core.plugins.osint import CollectorResult, OSINTPlugin
from drift.core.plugins.osint_memory import OSINTIntelMemory


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _slugify(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip().lower()).strip("._-")
    return slug or "target"


@dataclass(frozen=True)
class PlaybookStepSpec:
    """Single step in a repeatable OSINT research playbook."""

    step_id: str
    title: str
    action: str  # scope_check | dns | whois_rdap | cert_transparency | http_headers | github_recon | cve_from_observed_tech | cve_query | correlate
    description: str


@dataclass(frozen=True)
class PlaybookSpec:
    """Definition of a repeatable OSINT checklist."""

    name: str
    description: str
    target_kind: str  # host | github | cve
    steps: tuple[PlaybookStepSpec, ...]


@dataclass
class PlaybookStepOutcome:
    """Explicit execution record for one playbook checklist step."""

    step_id: str
    title: str
    action: str
    status: str  # ok | no_data | blocked_scope | error | skipped
    ok: bool
    duration_ms: float
    artifact_id: str | None = None
    facts_recorded: int = 0
    relations_recorded: int = 0
    summary: str = ""
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PlaybookRunResult:
    """Explicit result of running a full OSINT playbook."""

    run_id: str
    playbook_name: str
    target: str
    scope_id: str | None
    ok: bool
    status: str  # completed | partial | blocked_scope | failed
    started_at: str
    completed_at: str
    steps: list[PlaybookStepOutcome] = field(default_factory=list)
    correlation: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "playbook_name": self.playbook_name,
            "target": self.target,
            "scope_id": self.scope_id,
            "ok": self.ok,
            "status": self.status,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "steps": [s.to_dict() for s in self.steps],
            "correlation": self.correlation,
        }


PLAYBOOKS: dict[str, PlaybookSpec] = {
    "domain_passive_baseline": PlaybookSpec(
        name="domain_passive_baseline",
        description=(
            "Full passive baseline for an authorized domain: scope verification, "
            "DNS resolution, RDAP registration, Certificate Transparency SANs, "
            "HTTP headers/tech stack, and entity correlation."
        ),
        target_kind="host",
        steps=(
            PlaybookStepSpec(
                "01_scope",
                "Verify Target Authorization Scope",
                "scope_check",
                "Fail-closed verification against ScopeGate before any collector runs.",
            ),
            PlaybookStepSpec(
                "02_dns",
                "Passive DNS Resolution",
                "dns",
                "Resolve A/AAAA/MX/NS/TXT/CNAME records and link domain -> IP.",
            ),
            PlaybookStepSpec(
                "03_rdap",
                "WHOIS / RDAP Registration Lookup",
                "whois_rdap",
                "Collect registrar, handle, registration events, and nameservers.",
            ),
            PlaybookStepSpec(
                "04_ct",
                "Certificate Transparency Enumeration",
                "cert_transparency",
                "Extract historical certificates and SAN subdomains from CT logs.",
            ),
            PlaybookStepSpec(
                "05_headers",
                "HTTP Header & Tech Fingerprinting",
                "http_headers",
                "Inspect passive response headers, security posture, and tech hints.",
            ),
            PlaybookStepSpec(
                "06_correlate",
                "Correlate Entity Graph",
                "correlate",
                "Assemble multi-hop graph linking domain -> IPs -> certs -> tech.",
            ),
        ),
    ),
    "web_surface_triage": PlaybookSpec(
        name="web_surface_triage",
        description=(
            "Focused web surface check for an authorized host: scope check, DNS, "
            "HTTP headers & security headers, CVE advisory lookup on observed tech, "
            "and correlation."
        ),
        target_kind="host",
        steps=(
            PlaybookStepSpec(
                "01_scope",
                "Verify Target Authorization Scope",
                "scope_check",
                "Confirm host authorization before touching the network.",
            ),
            PlaybookStepSpec(
                "02_dns",
                "Passive DNS Resolution",
                "dns",
                "Map host to backing IP addresses.",
            ),
            PlaybookStepSpec(
                "03_headers",
                "HTTP Header & Security Posture",
                "http_headers",
                "Fingerprint server/framework headers and security headers.",
            ),
            PlaybookStepSpec(
                "04_cve_tech",
                "Advisory Lookup for Observed Tech",
                "cve_from_observed_tech",
                "Query public OSV advisories for technologies observed in headers.",
            ),
            PlaybookStepSpec(
                "05_correlate",
                "Correlate Surface & Advisories",
                "correlate",
                "Link host -> IPs -> tech -> CVEs.",
            ),
        ),
    ),
    "org_github_footprint": PlaybookSpec(
        name="org_github_footprint",
        description=(
            "Public GitHub organization or repository metadata footprint with "
            "automatic cross-linking to authorized domains."
        ),
        target_kind="github",
        steps=(
            PlaybookStepSpec(
                "01_scope",
                "Verify GitHub Authorization Scope",
                "scope_check",
                "Confirm GitHub org/repo is explicitly authorized.",
            ),
            PlaybookStepSpec(
                "02_github",
                "Collect Public GitHub Metadata",
                "github_recon",
                "Enumerate public repos, languages, default branches, and homepages.",
            ),
            PlaybookStepSpec(
                "03_correlate",
                "Correlate Org -> Repos -> Domains",
                "correlate",
                "Build correlation graph across org, repositories, and in-scope domains.",
            ),
        ),
    ),
    "cve_exposure_check": PlaybookSpec(
        name="cve_exposure_check",
        description=(
            "Scope-bound CVE or package advisory lookup with artifact provenance "
            "and correlation into target intel memory."
        ),
        target_kind="cve",
        steps=(
            PlaybookStepSpec(
                "01_scope",
                "Verify Engagement Scope for CVE Lookup",
                "scope_check",
                "Verify the CVE/advisory query is tied to an authorized scope.",
            ),
            PlaybookStepSpec(
                "02_cve",
                "Query Public Advisory Database",
                "cve_query",
                "Retrieve advisory summary and severity with SHA-256 provenance.",
            ),
            PlaybookStepSpec(
                "03_correlate",
                "Correlate Advisory Links",
                "correlate",
                "Build entity graph around the queried advisory/component.",
            ),
        ),
    ),
}


def list_playbooks() -> list[dict[str, Any]]:
    """Return metadata for all built-in repeatable OSINT playbooks."""
    return [
        {
            "name": spec.name,
            "description": spec.description,
            "target_kind": spec.target_kind,
            "step_count": len(spec.steps),
            "steps": [
                {"step_id": s.step_id, "title": s.title, "action": s.action}
                for s in spec.steps
            ],
        }
        for spec in PLAYBOOKS.values()
    ]


class EntityCorrelator:
    """Correlates domains -> IPs -> certs -> techs -> CVEs -> repos from intel memory."""

    def __init__(self, memory: OSINTIntelMemory):
        self.memory = memory

    def correlate(
        self,
        seed_target: str,
        *,
        scope_id: str | None = None,
        max_depth: int = 3,
    ) -> dict[str, Any]:
        graph = self.memory.correlate_graph(
            seed_target, scope_id=scope_id, max_depth=max_depth
        )
        by_type: dict[str, list[str]] = {}
        for node in graph["nodes"]:
            by_type.setdefault(node["type"], []).append(node["value"])
        for values in by_type.values():
            values.sort()

        # Gather active conflicts and unknowns across every correlated entity
        conflicts: list[dict[str, Any]] = []
        unknowns: list[dict[str, Any]] = []
        for node in graph["nodes"]:
            bundle = self.memory.query_entity(node["value"], scope_id=scope_id)
            conflicts.extend(bundle["facts"]["conflicting"])
            unknowns.extend(bundle["facts"]["unknown"])

        return {
            "seed": graph["seed"],
            "scope_id": scope_id,
            "max_depth": max_depth,
            "node_count": len(graph["nodes"]),
            "edge_count": len(graph["edges"]),
            "entities_by_type": by_type,
            "nodes": graph["nodes"],
            "edges": graph["edges"],
            "active_conflicts": conflicts,
            "recorded_unknowns": unknowns,
        }


class PlaybookRunner:
    """Executes repeatable OSINT checklists against OSINTPlugin with fail-closed gating."""

    def __init__(self, plugin: OSINTPlugin):
        self.plugin = plugin
        self.correlator = EntityCorrelator(plugin.memory)

    def run(
        self,
        playbook_name: str,
        target: str,
        *,
        scope_id: str | None = None,
        custom_spec: PlaybookSpec | None = None,
    ) -> PlaybookRunResult:
        spec = custom_spec or PLAYBOOKS.get(playbook_name)
        if spec is None:
            raise ValueError(
                f"Unknown playbook {playbook_name!r}. Available: {sorted(PLAYBOOKS)}"
            )

        run_id = f"pb_{secrets.token_hex(6)}"
        started_at = _utc_now()
        outcomes: list[PlaybookStepOutcome] = []
        resolved_scope: str | None = scope_id
        correlation_data: dict[str, Any] = {}
        observed_techs: list[str] = []
        blocked = False

        for idx, step in enumerate(spec.steps):
            t0 = time.perf_counter()

            if blocked:
                outcomes.append(
                    PlaybookStepOutcome(
                        step_id=step.step_id,
                        title=step.title,
                        action=step.action,
                        status="skipped",
                        ok=False,
                        duration_ms=0.0,
                        summary="Skipped after scope denial.",
                    )
                )
                continue

            if step.action == "scope_check":
                decision = self.plugin.check_scope(
                    target, kind=spec.target_kind, scope_id=resolved_scope
                )
                elapsed = round((time.perf_counter() - t0) * 1000, 2)
                if not decision.allowed:
                    blocked = True
                    outcomes.append(
                        PlaybookStepOutcome(
                            step_id=step.step_id,
                            title=step.title,
                            action=step.action,
                            status="blocked_scope",
                            ok=False,
                            duration_ms=elapsed,
                            summary=decision.reason,
                            error=decision.reason,
                        )
                    )
                else:
                    resolved_scope = decision.scope_id or resolved_scope
                    outcomes.append(
                        PlaybookStepOutcome(
                            step_id=step.step_id,
                            title=step.title,
                            action=step.action,
                            status="ok",
                            ok=True,
                            duration_ms=elapsed,
                            summary=decision.reason,
                        )
                    )
                continue

            if step.action == "correlate":
                correlation_data = self.correlator.correlate(
                    target, scope_id=resolved_scope
                )
                elapsed = round((time.perf_counter() - t0) * 1000, 2)
                outcomes.append(
                    PlaybookStepOutcome(
                        step_id=step.step_id,
                        title=step.title,
                        action=step.action,
                        status="ok",
                        ok=True,
                        duration_ms=elapsed,
                        summary=(
                            f"Correlated {correlation_data['node_count']} entities and "
                            f"{correlation_data['edge_count']} relations."
                        ),
                    )
                )
                continue

            if step.action == "cve_from_observed_tech":
                techs = list(dict.fromkeys(observed_techs))
                if not techs:
                    # Also check previously observed tech in intel memory
                    prev = self.plugin.memory.query_records(
                        scope_id=resolved_scope,
                        entity_value=target,
                        attribute="observed_tech",
                        status="observed",
                    )
                    techs = sorted({r.value for r in prev if r.value})
                if not techs:
                    elapsed = round((time.perf_counter() - t0) * 1000, 2)
                    outcomes.append(
                        PlaybookStepOutcome(
                            step_id=step.step_id,
                            title=step.title,
                            action=step.action,
                            status="no_data",
                            ok=True,
                            duration_ms=elapsed,
                            summary="No observed technologies available for CVE lookup.",
                        )
                    )
                    continue

                total_facts = 0
                total_rels = 0
                any_error: str | None = None
                last_art: str | None = None
                for tech in techs:
                    res = self.plugin.collect_cve_advisories(
                        tech,
                        scope_id=resolved_scope,
                        related_entity_type="tech",
                        related_entity_value=tech,
                    )
                    total_facts += res.facts_recorded
                    total_rels += res.relations_recorded
                    last_art = res.artifact_id or last_art
                    if not res.ok:
                        any_error = res.error
                elapsed = round((time.perf_counter() - t0) * 1000, 2)
                outcomes.append(
                    PlaybookStepOutcome(
                        step_id=step.step_id,
                        title=step.title,
                        action=step.action,
                        status="error"
                        if any_error
                        else ("ok" if total_facts else "no_data"),
                        ok=any_error is None,
                        duration_ms=elapsed,
                        artifact_id=last_art,
                        facts_recorded=total_facts,
                        relations_recorded=total_rels,
                        summary=f"Queried advisories for {len(techs)} observed tech(s): {', '.join(techs)}.",
                        error=any_error,
                    )
                )
                continue

            res = self._run_collector_action(
                step.action, target, scope_id=resolved_scope
            )
            elapsed = round((time.perf_counter() - t0) * 1000, 2)
            if step.action == "http_headers" and res.ok:
                observed_techs.extend(res.data.get("detected_tech") or [])
            if res.status == "blocked_scope":
                blocked = True
            outcomes.append(
                PlaybookStepOutcome(
                    step_id=step.step_id,
                    title=step.title,
                    action=step.action,
                    status=res.status,
                    ok=res.ok,
                    duration_ms=elapsed,
                    artifact_id=res.artifact_id,
                    facts_recorded=res.facts_recorded,
                    relations_recorded=res.relations_recorded,
                    summary=f"{res.collector}: {res.status} (facts={res.facts_recorded}, relations={res.relations_recorded})",
                    error=res.error,
                )
            )

        completed_at = _utc_now()
        if blocked:
            overall_status = "blocked_scope"
            overall_ok = False
        elif all(o.ok for o in outcomes):
            overall_status = "completed"
            overall_ok = True
        elif any(o.ok for o in outcomes):
            overall_status = "partial"
            overall_ok = False
        else:
            overall_status = "failed"
            overall_ok = False

        self.plugin.memory.record_playbook_run(
            run_id=run_id,
            playbook_name=spec.name,
            target=target,
            scope_id=resolved_scope,
            status=overall_status,
            started_at=started_at,
            completed_at=completed_at,
            steps=[o.to_dict() for o in outcomes],
        )

        return PlaybookRunResult(
            run_id=run_id,
            playbook_name=spec.name,
            target=target,
            scope_id=resolved_scope,
            ok=overall_ok,
            status=overall_status,
            started_at=started_at,
            completed_at=completed_at,
            steps=outcomes,
            correlation=correlation_data,
        )

    def _run_collector_action(
        self, action: str, target: str, *, scope_id: str | None
    ) -> CollectorResult:
        if action == "dns":
            return self.plugin.collect_dns(target)
        if action == "whois_rdap":
            return self.plugin.collect_whois_rdap(target)
        if action == "cert_transparency":
            return self.plugin.collect_cert_transparency(target)
        if action == "http_headers":
            return self.plugin.collect_http_headers(target)
        if action == "github_recon":
            return self.plugin.collect_github_recon(target)
        if action == "cve_query":
            return self.plugin.collect_cve_advisories(target, scope_id=scope_id)
        return CollectorResult(
            ok=False,
            status="error",
            collector=action,
            target=target,
            scope_id=scope_id,
            error=f"Unsupported playbook collector action: {action!r}",
        )


class DossierBuilder:
    """Generates structured JSON and Markdown target dossiers with full artifact citations."""

    SCHEMA_VERSION = "1.0"

    def __init__(self, plugin: OSINTPlugin):
        self.plugin = plugin
        self.memory = plugin.memory
        self.correlator = EntityCorrelator(plugin.memory)

    def build_json(
        self,
        target: str,
        *,
        scope_id: str | None = None,
        target_kind: str = "host",
        max_depth: int = 3,
    ) -> dict[str, Any]:
        decision = self.plugin.check_scope(target, kind=target_kind, scope_id=scope_id)
        effective_scope = scope_id or decision.scope_id
        correlation = self.correlator.correlate(
            target, scope_id=effective_scope, max_depth=max_depth
        )

        entities_detail: list[dict[str, Any]] = []
        artifact_ids: set[str] = set()
        totals = {"observed": 0, "conflicting": 0, "retired": 0, "unknown": 0}

        for node in correlation["nodes"]:
            bundle = self.memory.query_entity(node["value"], scope_id=effective_scope)
            entities_detail.append(
                {
                    "type": node["type"],
                    "value": node["value"],
                    "counts": bundle["counts"],
                    "facts": bundle["facts"],
                }
            )
            for state in totals:
                totals[state] += bundle["counts"].get(state, 0)
            for records in bundle["facts"].values():
                for rec in records:
                    if rec.get("artifact_id"):
                        artifact_ids.add(rec["artifact_id"])

        for edge in correlation["edges"]:
            if edge.get("artifact_id"):
                artifact_ids.add(edge["artifact_id"])

        artifacts: list[dict[str, Any]] = []
        for art_id in sorted(artifact_ids):
            art = self.memory.get_artifact(art_id)
            if art is not None:
                artifacts.append(
                    {
                        "artifact_id": art.artifact_id,
                        "collector": art.collector,
                        "target": art.target,
                        "source": art.source,
                        "captured_at": art.captured_at,
                        "sha256": art.sha256,
                    }
                )

        playbook_runs = self.memory.list_playbook_runs(
            target=target, scope_id=effective_scope
        )

        return {
            "schema_version": self.SCHEMA_VERSION,
            "generated_at": _utc_now(),
            "target": target.strip(),
            "scope_id": effective_scope,
            "scope_decision": decision.to_dict(),
            "epistemic_summary": {
                **totals,
                "artifacts": len(artifacts),
                "correlated_entities": correlation["node_count"],
                "relations": correlation["edge_count"],
            },
            "entities": entities_detail,
            "correlation_graph": {
                "entities_by_type": correlation["entities_by_type"],
                "nodes": correlation["nodes"],
                "edges": correlation["edges"],
            },
            "playbook_runs": playbook_runs,
            "artifacts": artifacts,
        }

    def build_markdown(
        self,
        target: str,
        *,
        scope_id: str | None = None,
        target_kind: str = "host",
        max_depth: int = 3,
    ) -> str:
        dossier = self.build_json(
            target, scope_id=scope_id, target_kind=target_kind, max_depth=max_depth
        )
        summary = dossier["epistemic_summary"]
        scope = dossier["scope_decision"]

        lines = [
            f"# OSINT Target Dossier: `{dossier['target']}`",
            "",
            f"- **Generated:** {dossier['generated_at']}",
            f"- **Scope ID:** `{dossier['scope_id'] or 'unscoped'}`",
            f"- **Authorization Status:** {'AUTHORIZED' if scope['allowed'] else 'DENIED'} ({scope['reason']})",
            "",
            "## Epistemic Integrity Summary",
            "",
            "| Observed | Conflicting | Retired | Unknown | Artifacts | Correlated Entities | Relations |",
            "|---:|---:|---:|---:|---:|---:|---:|",
            (
                f"| {summary['observed']} | {summary['conflicting']} | {summary['retired']} "
                f"| {summary['unknown']} | {summary['artifacts']} | {summary['correlated_entities']} "
                f"| {summary['relations']} |"
            ),
            "",
            "## Observed Intelligence (Artifact-Backed)",
            "",
        ]

        any_obs = False
        for ent in dossier["entities"]:
            obs_list = ent["facts"]["observed"]
            if not obs_list:
                continue
            any_obs = True
            lines.append(f"### `{ent['type']}`: `{ent['value']}`")
            for rec in obs_list:
                cite = rec["artifact_id"] or rec["source"]
                lines.append(
                    f"- **{rec['attribute']}**: `{rec['value']}` "
                    f"*(source: `{rec['source']}`, artifact: `{cite}`, observed: {rec['observed_at']})*"
                )
            lines.append("")
        if not any_obs:
            lines.append("_No verified observed facts recorded yet._\n")

        lines.append("## Unresolved Conflicts")
        lines.append("")
        any_conflict = False
        for ent in dossier["entities"]:
            for rec in ent["facts"]["conflicting"]:
                any_conflict = True
                cite = rec["artifact_id"] or rec["source"]
                lines.append(
                    f"- **[CONFLICT #{rec['id']}]** `{ent['value']}`.{rec['attribute']} = `{rec['value']}` "
                    f"*(source: `{rec['source']}`, artifact: `{cite}`, observed: {rec['observed_at']})*"
                )
        if not any_conflict:
            lines.append("_None._")
        lines.append("")

        lines.append("## Unknown / Unverified Attributes")
        lines.append("")
        any_unknown = False
        for ent in dossier["entities"]:
            for rec in ent["facts"]["unknown"]:
                any_unknown = True
                lines.append(
                    f"- **[UNKNOWN]** `{ent['value']}`.{rec['attribute']} "
                    f"*(source: `{rec['source']}`, checked: {rec['observed_at']})* — {rec['notes']}"
                )
        if not any_unknown:
            lines.append("_None recorded._")
        lines.append("")

        lines.append("## Retired / Superseded History")
        lines.append("")
        any_retired = False
        for ent in dossier["entities"]:
            for rec in ent["facts"]["retired"]:
                any_retired = True
                lines.append(
                    f"- **[RETIRED #{rec['id']}]** `{ent['value']}`.{rec['attribute']} = `{rec['value']}` "
                    f"*(superseded_by: `{rec['superseded_by']}`, observed: {rec['observed_at']})*"
                )
        if not any_retired:
            lines.append("_None._")
        lines.append("")

        lines.append("## Entity Correlation Map")
        lines.append("")
        edges = dossier["correlation_graph"]["edges"]
        if edges:
            lines.append(
                "| Source | Relation | Destination | Source Collector | Artifact |"
            )
            lines.append("|---|---|---|---|---|")
            for edge in edges:
                lines.append(
                    f"| `{edge['src_type']}:{edge['src_value']}` | `{edge['relation']}` "
                    f"| `{edge['dst_type']}:{edge['dst_value']}` | `{edge['source']}` "
                    f"| `{edge['artifact_id'] or 'n/a'}` |"
                )
        else:
            lines.append("_No correlated entity edges recorded yet._")
        lines.append("")

        lines.append("## Playbook Checklist Audit Trail")
        lines.append("")
        if dossier["playbook_runs"]:
            for run in dossier["playbook_runs"]:
                lines.append(
                    f"### `{run['playbook_name']}` (`{run['run_id']}`) — **{run['status']}**"
                )
                for step in run["steps"]:
                    mark = "x" if step["ok"] else " "
                    lines.append(
                        f"- [{mark}] `{step['step_id']}` {step['title']} — "
                        f"`{step['status']}` ({step['duration_ms']} ms): {step['summary']}"
                    )
                lines.append("")
        else:
            lines.append("_No playbook runs recorded for this target._\n")

        lines.append("## Evidence Artifact Manifest")
        lines.append("")
        if dossier["artifacts"]:
            lines.append(
                "| Artifact ID | Collector | Source | Captured (UTC) | SHA-256 |"
            )
            lines.append("|---|---|---|---|---|")
            for art in dossier["artifacts"]:
                lines.append(
                    f"| `{art['artifact_id']}` | `{art['collector']}` | `{art['source']}` "
                    f"| {art['captured_at']} | `{art['sha256'][:16]}...` |"
                )
        else:
            lines.append("_No artifacts linked._")
        lines.append("")
        lines.append(
            "---\n*Generated by DRIFT OSINT DossierBuilder — evidence-backed, scope-gated intelligence.*"
        )
        return "\n".join(lines)

    def export_dossier(
        self,
        target: str,
        output_dir: Path,
        *,
        scope_id: str | None = None,
        target_kind: str = "host",
        max_depth: int = 3,
    ) -> dict[str, Path]:
        """Write JSON + Markdown dossiers and seal them with a SHA256SUMS manifest."""
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        slug = _slugify(target)

        json_data = self.build_json(
            target, scope_id=scope_id, target_kind=target_kind, max_depth=max_depth
        )
        md_text = self.build_markdown(
            target, scope_id=scope_id, target_kind=target_kind, max_depth=max_depth
        )

        json_path = out / f"{slug}_dossier.json"
        md_path = out / f"{slug}_dossier.md"
        sums_path = out / "SHA256SUMS"

        json_text = (
            json.dumps(json_data, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
        )
        json_path.write_text(json_text, encoding="utf-8")
        md_path.write_text(md_text + "\n", encoding="utf-8")

        manifest_lines = []
        for path in (json_path, md_path):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            manifest_lines.append(f"{digest}  {path.name}\n")
        sums_path.write_text("".join(manifest_lines), encoding="utf-8")

        return {
            "json": json_path,
            "markdown": md_path,
            "sha256sums": sums_path,
        }


class OSINTPlaybookPlugin:
    """DRIFT cognitive plugin exposing OSINT playbooks, correlation, and dossier commands."""

    def __init__(self, plugin: OSINTPlugin | None = None):
        self.osint = plugin or OSINTPlugin()
        self.runner = PlaybookRunner(self.osint)
        self.dossiers = DossierBuilder(self.osint)

    def list_playbooks(self) -> list[dict[str, Any]]:
        return list_playbooks()

    def run_playbook(
        self, playbook_name: str, target: str, *, scope_id: str | None = None
    ) -> PlaybookRunResult:
        return self.runner.run(playbook_name, target, scope_id=scope_id)

    def correlate(
        self, target: str, *, scope_id: str | None = None, max_depth: int = 3
    ) -> dict[str, Any]:
        return self.runner.correlator.correlate(
            target, scope_id=scope_id, max_depth=max_depth
        )

    def build_dossier_json(
        self, target: str, *, scope_id: str | None = None, target_kind: str = "host"
    ) -> dict[str, Any]:
        return self.dossiers.build_json(
            target, scope_id=scope_id, target_kind=target_kind
        )

    def build_dossier_markdown(
        self, target: str, *, scope_id: str | None = None, target_kind: str = "host"
    ) -> str:
        return self.dossiers.build_markdown(
            target, scope_id=scope_id, target_kind=target_kind
        )

    def cycle(self, context: Any) -> dict[str, Any]:
        runs = self.osint.memory.list_playbook_runs()
        return {"ok": True, "playbook_runs": len(runs)}

    def format_prompt_snippet(self) -> str:
        """Summarize available OSINT playbooks and recorded run count."""
        try:
            runs = self.osint.memory.list_playbook_runs()
            names = ", ".join(sorted(self.list_playbooks()))
            return f"[OSINT Playbooks] available=({names}) recorded_runs={len(runs)}"
        except (OSError, RuntimeError, AttributeError):
            return ""


def _register() -> None:
    """Restart-safe self-registration into DRIFT's CognitiveArchitecture."""
    from drift.core.cognitive_architecture import (
        CognitiveArchitecture,
        CognitivePlugin,
    )

    arch = CognitiveArchitecture()
    existing = arch.get_plugin("osint_playbooks")
    if existing is not None:
        if existing.instance_factory is None:
            existing.instance_factory = OSINTPlaybookPlugin
        return

    arch.register(
        CognitivePlugin(
            name="osint_playbooks",
            description="Repeatable OSINT playbooks, entity correlation, and dossier reporting",
            module_path="drift.core.plugins.osint_playbooks",
            instance_factory=OSINTPlaybookPlugin,
            cycle_handler="cycle",
            cycle_frequency=5,
            cycle_condition="always",
            cycle_priority=65,
            prompt_formatter="format_prompt_snippet",
            prompt_priority=66,
            prompt_section="analysis",
            commands={
                "osint_playbooks": "list_playbooks",
                "osint_run_playbook": "run_playbook",
                "osint_correlate": "correlate",
                "osint_dossier_json": "build_dossier_json",
                "osint_dossier_md": "build_dossier_markdown",
            },
        )
    )


_register()
