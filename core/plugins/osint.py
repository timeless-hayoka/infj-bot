"""Scope-gated OSINT Cognitive Plugin for DRIFT.

Provides passive, authorization-gated OSINT collectors wired cleanly into
DRIFT's CognitiveArchitecture plugin system with:
  - Strict fail-closed scope enforcement (explicit out-of-scope precedence,
    exact/subdomain/CIDR/GitHub/CVE boundaries, SSRF protection)
  - Explicit structured success/failure results (never silent None)
  - Automatic artifact hashing and epistemic fact/relation recording in OSINTIntelMemory
  - Restart-safe factory restoration in CognitiveArchitecture
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from drift.core.config import DEFAULT_AUTHORIZED_TARGETS
from drift.core.plugins.osint_memory import (
    OSINT_INTEL_DB,
    OSINTIntelMemory,
)

logger = logging.getLogger("drift.osint")

CVE_PATTERN = re.compile(r"^CVE-\d{4}-\d{4,}$", re.IGNORECASE)
GITHUB_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GITHUB_ORG_PATTERN = re.compile(r"^[A-Za-z0-9-]+$")
USER_AGENT = "DRIFT-OSINT/1.0 (passive-research; authorized-scope-only)"

DEFAULT_TIMEOUT_SECONDS = 15

# Tech-stack signature hints extracted passively from HTTP response headers
HEADER_TECH_HINTS: tuple[tuple[str, str, str], ...] = (
    ("server", "nginx", "nginx"),
    ("server", "apache", "apache"),
    ("server", "cloudflare", "cloudflare"),
    ("server", "caddy", "caddy"),
    ("server", "envoy", "envoy"),
    ("server", "gunicorn", "gunicorn"),
    ("server", "uvicorn", "uvicorn"),
    ("x-powered-by", "express", "express"),
    ("x-powered-by", "next.js", "nextjs"),
    ("x-powered-by", "php", "php"),
    ("x-powered-by", "asp.net", "aspnet"),
    ("x-vercel-id", "", "vercel"),
    ("cf-ray", "", "cloudflare"),
    ("x-amz-cf-id", "", "aws-cloudfront"),
)

SECURITY_HEADERS: tuple[str, ...] = (
    "strict-transport-security",
    "content-security-policy",
    "x-frame-options",
    "x-content-type-options",
    "referrer-policy",
    "permissions-policy",
)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _extract_host(target: str) -> str:
    raw = (target or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        return (parsed.hostname or "").strip().lower().rstrip(".")
    host = raw.split("/")[0].split(":")[0].strip().lower().rstrip(".")
    return host


def _is_ip_literal(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def _is_non_public_ip(value: str) -> bool:
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return False
    return bool(
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _normalize_github_target(target: str) -> str:
    raw = (target or "").strip()
    if raw.lower().startswith(("https://github.com/", "http://github.com/")):
        parsed = urllib.parse.urlparse(raw)
        path = parsed.path.strip("/")
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2:
            return f"{parts[0]}/{parts[1].removesuffix('.git')}".lower()
        if len(parts) == 1:
            return parts[0].lower()
    if raw.lower().startswith("github:"):
        raw = raw[len("github:") :].strip("/")
    return raw.strip("/").lower()


@dataclass(frozen=True)
class ScopeRule:
    """An explicit authorization rule for OSINT collection."""

    pattern: str
    scope: str = "in"  # "in" | "out"
    scope_id: str = "default"
    rule_type: str = "auto"  # auto | domain | wildcard | ip | cidr | github | cve
    notes: str = ""

    def normalized_type(self) -> str:
        if self.rule_type != "auto":
            return self.rule_type.lower()
        p = self.pattern.strip().lower()
        if p.startswith("github:"):
            return "github"
        if p.startswith("cve:") or CVE_PATTERN.match(p):
            return "cve"
        if p.startswith("*."):
            return "wildcard"
        if "/" in p and not p.startswith(("http://", "https://")):
            try:
                ipaddress.ip_network(p, strict=False)
                return "cidr"
            except ValueError:
                pass
        if _is_ip_literal(p):
            return "ip"
        return "domain"


@dataclass
class ScopeDecision:
    """Explicit result of checking a target against ScopeGate."""

    allowed: bool
    target: str
    target_kind: str
    reason: str
    matched_rule: str | None = None
    scope_id: str | None = None
    timestamp: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CollectorResult:
    """Explicit success/failure envelope returned by every OSINT collector."""

    ok: bool
    status: str  # "ok" | "blocked_scope" | "no_data" | "error"
    collector: str
    target: str
    scope_id: str | None = None
    artifact_id: str | None = None
    facts_recorded: int = 0
    relations_recorded: int = 0
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    timestamp: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ScopeGate:
    """Strict, fail-closed authorization gate for OSINT operations.

    Invariants:
      1. Empty scope denies every target (fail-closed).
      2. Explicit out-of-scope rules always override broader in-scope rules.
      3. Wildcard `*.example.com` matches subdomains (`a.example.com`) and never
         unrelated suffixes like `evil-example.com`.
      4. Private/loopback/link-local IPs are denied unless explicitly listed by
         an in-scope IP or CIDR rule.
    """

    def __init__(self, rules: list[ScopeRule] | None = None):
        self._rules: list[ScopeRule] = list(rules or [])
        self._audit_log: list[dict[str, Any]] = []

    @classmethod
    def from_env(cls, scope_id: str = "env") -> ScopeGate:
        rules = [
            ScopeRule(pattern=t, scope="in", scope_id=scope_id)
            for t in sorted(DEFAULT_AUTHORIZED_TARGETS)
            if t
        ]
        return cls(rules)

    @classmethod
    def from_target_manager(cls, manager: Any) -> ScopeGate:
        rules: list[ScopeRule] = []
        for target in manager.list_targets():
            if target.scope in {"in", "out"} and target.asset:
                rules.append(
                    ScopeRule(
                        pattern=target.asset,
                        scope=target.scope,
                        scope_id=target.program_id
                        or target.program_name
                        or "bugbounty",
                        notes=target.notes,
                    )
                )
        return cls(rules)

    def add_rule(self, rule: ScopeRule) -> None:
        if rule.scope not in {"in", "out"}:
            raise ValueError(
                f"ScopeRule.scope must be 'in' or 'out', got {rule.scope!r}"
            )
        if not rule.pattern or not rule.pattern.strip():
            raise ValueError("ScopeRule.pattern must be non-empty")
        self._rules.append(rule)

    def list_rules(self) -> list[ScopeRule]:
        return list(self._rules)

    def list_scope_ids(self) -> set[str]:
        return {r.scope_id for r in self._rules if r.scope == "in"}

    def get_audit_log(self) -> list[dict[str, Any]]:
        return list(self._audit_log)

    def _record_decision(self, decision: ScopeDecision) -> ScopeDecision:
        self._audit_log.append(decision.to_dict())
        return decision

    def _matches_host_rule(self, host: str, rule: ScopeRule) -> bool:
        rtype = rule.normalized_type()
        pat = rule.pattern.strip().lower().rstrip(".")

        if rtype == "domain":
            return host == _extract_host(pat)
        if rtype == "wildcard":
            base = pat.removeprefix("*.").strip(".")
            if not base:
                return False
            return host.endswith("." + base)
        if rtype == "ip":
            return host == pat
        if rtype == "cidr":
            try:
                addr = ipaddress.ip_address(host)
                net = ipaddress.ip_network(pat, strict=False)
                return addr in net
            except ValueError:
                return False
        return False

    def _matches_github_rule(self, target_norm: str, rule: ScopeRule) -> bool:
        if rule.normalized_type() != "github":
            return False
        pat = _normalize_github_target(rule.pattern)
        if not pat:
            return False
        if "/" in pat:
            return target_norm == pat
        # Org rule: matches org itself or any org/<repo>
        return target_norm == pat or target_norm.startswith(pat + "/")

    def check_host(self, target: str) -> ScopeDecision:
        """Check whether a domain, URL, or IP is explicitly in-scope."""
        host = _extract_host(target)
        if not host:
            return self._record_decision(
                ScopeDecision(
                    allowed=False,
                    target=target,
                    target_kind="host",
                    reason="Empty or unparseable host target.",
                )
            )

        if not self._rules:
            return self._record_decision(
                ScopeDecision(
                    allowed=False,
                    target=host,
                    target_kind="host",
                    reason="Fail-closed: no authorized scope rules configured.",
                )
            )

        # Out-of-scope rules always win
        for rule in self._rules:
            if rule.scope == "out" and self._matches_host_rule(host, rule):
                return self._record_decision(
                    ScopeDecision(
                        allowed=False,
                        target=host,
                        target_kind="host",
                        reason=f"Explicitly out-of-scope by rule '{rule.pattern}'.",
                        matched_rule=rule.pattern,
                        scope_id=rule.scope_id,
                    )
                )

        # Check explicit in-scope rules
        for rule in self._rules:
            if rule.scope == "in" and self._matches_host_rule(host, rule):
                rtype = rule.normalized_type()
                if _is_non_public_ip(host) and rtype not in {"ip", "cidr"}:
                    return self._record_decision(
                        ScopeDecision(
                            allowed=False,
                            target=host,
                            target_kind="host",
                            reason="Blocked non-public IP without explicit IP/CIDR allowlist rule.",
                            matched_rule=rule.pattern,
                            scope_id=rule.scope_id,
                        )
                    )
                return self._record_decision(
                    ScopeDecision(
                        allowed=True,
                        target=host,
                        target_kind="host",
                        reason=f"Authorized by in-scope rule '{rule.pattern}'.",
                        matched_rule=rule.pattern,
                        scope_id=rule.scope_id,
                    )
                )

        return self._record_decision(
            ScopeDecision(
                allowed=False,
                target=host,
                target_kind="host",
                reason="Target does not match any authorized in-scope rule.",
            )
        )

    def check_github(self, org_or_repo: str) -> ScopeDecision:
        """Check whether a GitHub organization or repository is explicitly in-scope."""
        norm = _normalize_github_target(org_or_repo)
        if not norm or not (
            GITHUB_REPO_PATTERN.match(norm) or GITHUB_ORG_PATTERN.match(norm)
        ):
            return self._record_decision(
                ScopeDecision(
                    allowed=False,
                    target=org_or_repo,
                    target_kind="github",
                    reason="Invalid GitHub org or org/repo identifier.",
                )
            )

        if not self._rules:
            return self._record_decision(
                ScopeDecision(
                    allowed=False,
                    target=norm,
                    target_kind="github",
                    reason="Fail-closed: no authorized scope rules configured.",
                )
            )

        for rule in self._rules:
            if rule.scope == "out" and self._matches_github_rule(norm, rule):
                return self._record_decision(
                    ScopeDecision(
                        allowed=False,
                        target=norm,
                        target_kind="github",
                        reason=f"Explicitly out-of-scope by rule '{rule.pattern}'.",
                        matched_rule=rule.pattern,
                        scope_id=rule.scope_id,
                    )
                )

        for rule in self._rules:
            if rule.scope == "in" and self._matches_github_rule(norm, rule):
                return self._record_decision(
                    ScopeDecision(
                        allowed=True,
                        target=norm,
                        target_kind="github",
                        reason=f"Authorized by GitHub scope rule '{rule.pattern}'.",
                        matched_rule=rule.pattern,
                        scope_id=rule.scope_id,
                    )
                )

        return self._record_decision(
            ScopeDecision(
                allowed=False,
                target=norm,
                target_kind="github",
                reason="GitHub target does not match any authorized in-scope rule.",
            )
        )

    def check_cve_query(self, query: str, scope_id: str | None = None) -> ScopeDecision:
        """Authorize a CVE/advisory lookup when bound to an active authorized scope."""
        cleaned = (query or "").strip()
        if not cleaned:
            return self._record_decision(
                ScopeDecision(
                    allowed=False,
                    target=query,
                    target_kind="cve",
                    reason="Empty CVE/advisory query.",
                )
            )

        active_scopes = self.list_scope_ids()
        if not active_scopes:
            return self._record_decision(
                ScopeDecision(
                    allowed=False,
                    target=cleaned,
                    target_kind="cve",
                    reason="Fail-closed: CVE lookups require an active authorized scope.",
                )
            )

        target_scope = scope_id.strip() if scope_id else None
        if target_scope:
            if target_scope in active_scopes:
                return self._record_decision(
                    ScopeDecision(
                        allowed=True,
                        target=cleaned,
                        target_kind="cve",
                        reason=f"CVE/advisory lookup bound to authorized scope '{target_scope}'.",
                        matched_rule=f"scope:{target_scope}",
                        scope_id=target_scope,
                    )
                )
            return self._record_decision(
                ScopeDecision(
                    allowed=False,
                    target=cleaned,
                    target_kind="cve",
                    reason=f"Scope '{target_scope}' has no authorized in-scope assets.",
                )
            )

        # Fallback: explicit CVE rule match
        upper = cleaned.upper()
        for rule in self._rules:
            if rule.scope == "in" and rule.normalized_type() == "cve":
                pat = rule.pattern.strip().upper().removeprefix("CVE:")
                if pat in {"*", upper}:
                    return self._record_decision(
                        ScopeDecision(
                            allowed=True,
                            target=cleaned,
                            target_kind="cve",
                            reason=f"Authorized by CVE rule '{rule.pattern}'.",
                            matched_rule=rule.pattern,
                            scope_id=rule.scope_id,
                        )
                    )

        return self._record_decision(
            ScopeDecision(
                allowed=False,
                target=cleaned,
                target_kind="cve",
                reason="Provide an authorized scope_id or explicit CVE scope rule.",
            )
        )


# ── Default Passive Transports (overridable for offline/deterministic tests) ──


def _default_http_fetch(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Perform a single passive HTTP request with stdlib urllib (no redirect bypass)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")

    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json, */*;q=0.8"}
    if headers:
        req_headers.update(headers)

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw_bytes = resp.read(512 * 1024)
            return {
                "url": url,
                "status_code": int(resp.status),
                "headers": {k.lower(): v for k, v in resp.headers.items()},
                "body": raw_bytes.decode("utf-8", errors="replace"),
            }
    except urllib.error.HTTPError as exc:
        raw_bytes = exc.read(64 * 1024) if exc.fp else b""
        return {
            "url": url,
            "status_code": int(exc.code),
            "headers": {
                k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])
            },
            "body": raw_bytes.decode("utf-8", errors="replace"),
        }


def _default_dns_resolve(domain: str) -> dict[str, list[str]]:
    """Passive local resolver returning A and AAAA addresses via getaddrinfo."""
    records: dict[str, list[str]] = {"A": [], "AAAA": []}
    for family, key in ((socket.AF_INET, "A"), (socket.AF_INET6, "AAAA")):
        try:
            infos = socket.getaddrinfo(
                domain, None, family=family, type=socket.SOCK_STREAM
            )
            ips = sorted({info[4][0] for info in infos if info and info[4]})
            records[key] = ips
        except socket.gaierror:
            continue
    return {k: v for k, v in records.items() if v}


# ── OSINT Cognitive Plugin ──────────────────────────────────────────


class OSINTPlugin:
    """DRIFT cognitive plugin for scope-gated passive OSINT & evidence-backed memory."""

    def __init__(
        self,
        *,
        db_path: Path | None = None,
        scope_gate: ScopeGate | None = None,
        http_fetcher: Callable[..., dict[str, Any]] | None = None,
        dns_resolver: Callable[[str], dict[str, list[str]]] | None = None,
    ):
        self.memory = OSINTIntelMemory(db_path=db_path or OSINT_INTEL_DB)
        if scope_gate is not None:
            self.scope_gate = scope_gate
            self._persist_scope_rules = False
        else:
            gate = ScopeGate.from_env()
            for row in self.memory.list_scope_rules():
                gate.add_rule(
                    ScopeRule(
                        pattern=row["pattern"],
                        scope=row["scope"],
                        scope_id=row["scope_id"],
                        rule_type=row["rule_type"],
                        notes=row["notes"],
                    )
                )
            self.scope_gate = gate
            self._persist_scope_rules = True
        self._http_fetch = http_fetcher or _default_http_fetch
        self._dns_resolve = dns_resolver or _default_dns_resolve
        self.last_cycle_ok: bool | None = None
        self.last_cycle_summary: str = ""

    # ── Scope Management ────────────────────────────────────────────

    def add_scope_rule(
        self,
        pattern: str,
        *,
        scope: str = "in",
        scope_id: str = "default",
        rule_type: str = "auto",
        notes: str = "",
        persist: bool | None = None,
    ) -> ScopeRule:
        rule = ScopeRule(
            pattern=pattern,
            scope=scope,
            scope_id=scope_id,
            rule_type=rule_type,
            notes=notes,
        )
        self.scope_gate.add_rule(rule)
        should_persist = self._persist_scope_rules if persist is None else persist
        if should_persist:
            self.memory.add_scope_rule(
                pattern=pattern,
                scope=scope,
                scope_id=scope_id,
                rule_type=rule_type,
                notes=notes,
            )
        return rule

    def check_scope(
        self, target: str, kind: str = "host", scope_id: str | None = None
    ) -> ScopeDecision:
        if kind == "github":
            return self.scope_gate.check_github(target)
        if kind == "cve":
            return self.scope_gate.check_cve_query(target, scope_id=scope_id)
        return self.scope_gate.check_host(target)

    # ── Collector 1: Passive DNS ────────────────────────────────────

    def collect_dns(self, domain: str) -> CollectorResult:
        """Passively resolve DNS records for an in-scope domain and persist evidence."""
        decision = self.scope_gate.check_host(domain)
        if not decision.allowed:
            return CollectorResult(
                ok=False,
                status="blocked_scope",
                collector="dns",
                target=decision.target,
                scope_id=decision.scope_id,
                error=decision.reason,
            )

        host = decision.target
        scope_id = decision.scope_id or "default"
        try:
            records = self._dns_resolve(host)
        except Exception as exc:
            logger.exception("Passive DNS collector failed for %s", host)
            return CollectorResult(
                ok=False,
                status="error",
                collector="dns",
                target=host,
                scope_id=scope_id,
                error=f"{type(exc).__name__}: {exc}",
            )

        artifact = self.memory.record_artifact(
            scope_id=scope_id,
            collector="dns",
            target=host,
            source="passive_dns",
            payload={"domain": host, "records": records},
        )

        facts = 0
        relations = 0
        for rtype, values in sorted((records or {}).items()):
            clean_type = str(rtype).strip().lower()
            for raw_val in values or []:
                val = str(raw_val).strip()
                if not val:
                    continue
                self.memory.record_fact(
                    scope_id=scope_id,
                    entity_type="domain",
                    entity_value=host,
                    attribute=f"dns_{clean_type}",
                    value=val,
                    source="passive_dns",
                    artifact_id=artifact.artifact_id,
                    multi_value=True,
                )
                facts += 1
                if clean_type in {"a", "aaaa"} and _is_ip_literal(val):
                    self.memory.link_entities(
                        scope_id=scope_id,
                        src_type="domain",
                        src_value=host,
                        relation="resolves_to",
                        dst_type="ip",
                        dst_value=val,
                        source="passive_dns",
                        artifact_id=artifact.artifact_id,
                    )
                    relations += 1

        if facts == 0:
            self.memory.record_unknown(
                scope_id=scope_id,
                entity_type="domain",
                entity_value=host,
                attribute="dns_records",
                source="passive_dns",
                artifact_id=artifact.artifact_id,
            )
            return CollectorResult(
                ok=True,
                status="no_data",
                collector="dns",
                target=host,
                scope_id=scope_id,
                artifact_id=artifact.artifact_id,
                facts_recorded=0,
                relations_recorded=0,
                data={"domain": host, "records": {}},
            )

        return CollectorResult(
            ok=True,
            status="ok",
            collector="dns",
            target=host,
            scope_id=scope_id,
            artifact_id=artifact.artifact_id,
            facts_recorded=facts,
            relations_recorded=relations,
            data={"domain": host, "records": records},
        )

    # ── Collector 2: Passive WHOIS / RDAP ───────────────────────────

    def collect_whois_rdap(self, target: str) -> CollectorResult:
        """Query passive RDAP registration data for an in-scope domain or IP."""
        decision = self.scope_gate.check_host(target)
        if not decision.allowed:
            return CollectorResult(
                ok=False,
                status="blocked_scope",
                collector="whois_rdap",
                target=decision.target,
                scope_id=decision.scope_id,
                error=decision.reason,
            )

        host = decision.target
        scope_id = decision.scope_id or "default"
        is_ip = _is_ip_literal(host)
        entity_type = "ip" if is_ip else "domain"
        endpoint = (
            f"https://rdap.org/ip/{urllib.parse.quote(host)}"
            if is_ip
            else f"https://rdap.org/domain/{urllib.parse.quote(host)}"
        )

        try:
            resp = self._http_fetch(endpoint, method="GET")
            status_code = int(resp.get("status_code", 0))
            if status_code >= 400 or status_code == 0:
                self.memory.record_unknown(
                    scope_id=scope_id,
                    entity_type=entity_type,
                    entity_value=host,
                    attribute="rdap_registration",
                    source=endpoint,
                    notes=f"RDAP returned HTTP {status_code}; registration state is unknown.",
                )
                return CollectorResult(
                    ok=False,
                    status="error",
                    collector="whois_rdap",
                    target=host,
                    scope_id=scope_id,
                    error=f"RDAP HTTP {status_code}",
                    data={"status_code": status_code},
                )
            payload = json.loads(resp.get("body") or "{}")
        except Exception as exc:
            logger.exception("RDAP collector failed for %s", host)
            return CollectorResult(
                ok=False,
                status="error",
                collector="whois_rdap",
                target=host,
                scope_id=scope_id,
                error=f"{type(exc).__name__}: {exc}",
            )

        artifact = self.memory.record_artifact(
            scope_id=scope_id,
            collector="whois_rdap",
            target=host,
            source=endpoint,
            payload=payload,
        )

        facts = 0
        relations = 0
        extracted: dict[str, Any] = {}

        if payload.get("handle"):
            extracted["handle"] = str(payload["handle"])
            self.memory.record_fact(
                scope_id=scope_id,
                entity_type=entity_type,
                entity_value=host,
                attribute="rdap_handle",
                value=extracted["handle"],
                source="rdap",
                artifact_id=artifact.artifact_id,
            )
            facts += 1

        if payload.get("name"):
            extracted["network_name"] = str(payload["name"])
            self.memory.record_fact(
                scope_id=scope_id,
                entity_type=entity_type,
                entity_value=host,
                attribute="rdap_name",
                value=extracted["network_name"],
                source="rdap",
                artifact_id=artifact.artifact_id,
            )
            facts += 1

        for event in payload.get("events") or []:
            action = (
                str(event.get("eventAction") or "").strip().lower().replace(" ", "_")
            )
            date_val = str(event.get("eventDate") or "").strip()
            if action and date_val:
                extracted[f"event_{action}"] = date_val
                self.memory.record_fact(
                    scope_id=scope_id,
                    entity_type=entity_type,
                    entity_value=host,
                    attribute=f"rdap_{action}",
                    value=date_val,
                    source="rdap",
                    artifact_id=artifact.artifact_id,
                )
                facts += 1

        nameservers: list[str] = []
        for ns in payload.get("nameservers") or []:
            ldh = str(ns.get("ldhName") or "").strip().lower().rstrip(".")
            if ldh:
                nameservers.append(ldh)
                self.memory.record_fact(
                    scope_id=scope_id,
                    entity_type=entity_type,
                    entity_value=host,
                    attribute="nameserver",
                    value=ldh,
                    source="rdap",
                    artifact_id=artifact.artifact_id,
                    multi_value=True,
                )
                facts += 1
        if nameservers:
            extracted["nameservers"] = sorted(set(nameservers))

        registrar = _extract_rdap_registrar(payload)
        if registrar:
            extracted["registrar"] = registrar
            self.memory.record_fact(
                scope_id=scope_id,
                entity_type=entity_type,
                entity_value=host,
                attribute="registrar",
                value=registrar,
                source="rdap",
                artifact_id=artifact.artifact_id,
            )
            self.memory.link_entities(
                scope_id=scope_id,
                src_type=entity_type,
                src_value=host,
                relation="registered_by",
                dst_type="org",
                dst_value=registrar,
                source="rdap",
                artifact_id=artifact.artifact_id,
            )
            facts += 1
            relations += 1

        if facts == 0:
            self.memory.record_unknown(
                scope_id=scope_id,
                entity_type=entity_type,
                entity_value=host,
                attribute="rdap_registration",
                source="rdap",
                artifact_id=artifact.artifact_id,
            )
            return CollectorResult(
                ok=True,
                status="no_data",
                collector="whois_rdap",
                target=host,
                scope_id=scope_id,
                artifact_id=artifact.artifact_id,
                data=extracted,
            )

        return CollectorResult(
            ok=True,
            status="ok",
            collector="whois_rdap",
            target=host,
            scope_id=scope_id,
            artifact_id=artifact.artifact_id,
            facts_recorded=facts,
            relations_recorded=relations,
            data=extracted,
        )

    # ── Collector 3: Passive Certificate Transparency ───────────────

    def collect_cert_transparency(self, domain: str) -> CollectorResult:
        """Query passive Certificate Transparency logs (crt.sh) for an in-scope domain."""
        decision = self.scope_gate.check_host(domain)
        if not decision.allowed:
            return CollectorResult(
                ok=False,
                status="blocked_scope",
                collector="cert_transparency",
                target=decision.target,
                scope_id=decision.scope_id,
                error=decision.reason,
            )

        host = decision.target
        scope_id = decision.scope_id or "default"
        endpoint = f"https://crt.sh/?q=%25.{urllib.parse.quote(host)}&output=json"

        try:
            resp = self._http_fetch(endpoint, method="GET")
            status_code = int(resp.get("status_code", 0))
            if status_code >= 400 or status_code == 0:
                return CollectorResult(
                    ok=False,
                    status="error",
                    collector="cert_transparency",
                    target=host,
                    scope_id=scope_id,
                    error=f"CT log HTTP {status_code}",
                )
            entries = json.loads(resp.get("body") or "[]")
            if not isinstance(entries, list):
                raise TypeError("CT response payload must be a JSON list")
        except Exception as exc:
            logger.exception("CT collector failed for %s", host)
            return CollectorResult(
                ok=False,
                status="error",
                collector="cert_transparency",
                target=host,
                scope_id=scope_id,
                error=f"{type(exc).__name__}: {exc}",
            )

        artifact = self.memory.record_artifact(
            scope_id=scope_id,
            collector="cert_transparency",
            target=host,
            source=endpoint,
            payload=entries,
        )

        subdomains: set[str] = set()
        cert_ids: set[str] = set()
        facts = 0
        relations = 0

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            cert_id = str(entry.get("id") or entry.get("serial_number") or "").strip()
            issuer = str(entry.get("issuer_name") or "").strip()
            not_after = str(entry.get("not_after") or "").strip()
            names_raw = str(entry.get("name_value") or entry.get("common_name") or "")

            if cert_id:
                cert_label = f"crtsh:{cert_id}"
                if cert_label not in cert_ids:
                    cert_ids.add(cert_label)
                    self.memory.link_entities(
                        scope_id=scope_id,
                        src_type="domain",
                        src_value=host,
                        relation="covered_by_cert",
                        dst_type="cert",
                        dst_value=cert_label,
                        source="crt.sh",
                        artifact_id=artifact.artifact_id,
                    )
                    relations += 1
                    if issuer:
                        self.memory.record_fact(
                            scope_id=scope_id,
                            entity_type="cert",
                            entity_value=cert_label,
                            attribute="issuer",
                            value=issuer,
                            source="crt.sh",
                            artifact_id=artifact.artifact_id,
                        )
                        facts += 1
                    if not_after:
                        self.memory.record_fact(
                            scope_id=scope_id,
                            entity_type="cert",
                            entity_value=cert_label,
                            attribute="not_after",
                            value=not_after,
                            source="crt.sh",
                            artifact_id=artifact.artifact_id,
                        )
                        facts += 1

            for line in names_raw.splitlines():
                candidate = line.strip().lower().removeprefix("*.").rstrip(".")
                if not candidate or candidate == host:
                    continue
                if candidate.endswith("." + host):
                    subdomains.add(candidate)

        for sub in sorted(subdomains):
            self.memory.record_fact(
                scope_id=scope_id,
                entity_type="domain",
                entity_value=host,
                attribute="ct_subdomain",
                value=sub,
                source="crt.sh",
                artifact_id=artifact.artifact_id,
                multi_value=True,
            )
            self.memory.link_entities(
                scope_id=scope_id,
                src_type="subdomain",
                src_value=sub,
                relation="subdomain_of",
                dst_type="domain",
                dst_value=host,
                source="crt.sh",
                artifact_id=artifact.artifact_id,
            )
            facts += 1
            relations += 1

        if facts == 0 and relations == 0:
            self.memory.record_unknown(
                scope_id=scope_id,
                entity_type="domain",
                entity_value=host,
                attribute="ct_certificates",
                source="crt.sh",
                artifact_id=artifact.artifact_id,
            )
            return CollectorResult(
                ok=True,
                status="no_data",
                collector="cert_transparency",
                target=host,
                scope_id=scope_id,
                artifact_id=artifact.artifact_id,
                data={"domain": host, "subdomains": [], "certificates": []},
            )

        return CollectorResult(
            ok=True,
            status="ok",
            collector="cert_transparency",
            target=host,
            scope_id=scope_id,
            artifact_id=artifact.artifact_id,
            facts_recorded=facts,
            relations_recorded=relations,
            data={
                "domain": host,
                "subdomains": sorted(subdomains),
                "certificates": sorted(cert_ids),
            },
        )

    # ── Collector 4: Passive HTTP Header & Tech Fingerprinting ──────

    def collect_http_headers(self, url_or_host: str) -> CollectorResult:
        """Passively inspect HTTP response headers & tech indicators for an in-scope target."""
        url = (
            url_or_host.strip()
            if "://" in url_or_host
            else f"https://{url_or_host.strip()}"
        )
        decision = self.scope_gate.check_host(url)
        if not decision.allowed:
            return CollectorResult(
                ok=False,
                status="blocked_scope",
                collector="http_headers",
                target=decision.target,
                scope_id=decision.scope_id,
                error=decision.reason,
            )

        host = decision.target
        scope_id = decision.scope_id or "default"

        try:
            resp = self._http_fetch(url, method="HEAD")
            if int(resp.get("status_code", 0)) in {405, 501}:
                resp = self._http_fetch(url, method="GET")
        except Exception as exc:
            logger.exception("HTTP header collector failed for %s", url)
            return CollectorResult(
                ok=False,
                status="error",
                collector="http_headers",
                target=host,
                scope_id=scope_id,
                error=f"{type(exc).__name__}: {exc}",
            )

        headers = {k.lower(): str(v) for k, v in (resp.get("headers") or {}).items()}
        status_code = int(resp.get("status_code", 0))

        # Re-validate any redirect location against scope (never silently follow out-of-scope)
        redirect_location = headers.get("location")
        redirect_in_scope: bool | None = None
        if redirect_location:
            resolved_redirect = urllib.parse.urljoin(url, redirect_location)
            redirect_decision = self.scope_gate.check_host(resolved_redirect)
            redirect_in_scope = redirect_decision.allowed

        artifact = self.memory.record_artifact(
            scope_id=scope_id,
            collector="http_headers",
            target=host,
            source=url,
            payload={
                "url": url,
                "status_code": status_code,
                "headers": headers,
                "redirect_in_scope": redirect_in_scope,
            },
        )

        facts = 0
        relations = 0
        detected_tech: set[str] = set()

        if status_code > 0:
            self.memory.record_fact(
                scope_id=scope_id,
                entity_type="domain",
                entity_value=host,
                attribute="http_status",
                value=str(status_code),
                source="http_headers",
                artifact_id=artifact.artifact_id,
            )
            facts += 1

        for header_name in ("server", "x-powered-by"):
            if headers.get(header_name):
                self.memory.record_fact(
                    scope_id=scope_id,
                    entity_type="domain",
                    entity_value=host,
                    attribute=f"http_{header_name.replace('-', '_')}",
                    value=headers[header_name],
                    source="http_headers",
                    artifact_id=artifact.artifact_id,
                )
                facts += 1

        present_sec_headers: list[str] = []
        missing_sec_headers: list[str] = []
        for sec_h in SECURITY_HEADERS:
            if sec_h in headers:
                present_sec_headers.append(sec_h)
                self.memory.record_fact(
                    scope_id=scope_id,
                    entity_type="domain",
                    entity_value=host,
                    attribute=f"header_{sec_h.replace('-', '_')}",
                    value=headers[sec_h],
                    source="http_headers",
                    artifact_id=artifact.artifact_id,
                )
                facts += 1
            else:
                missing_sec_headers.append(sec_h)

        for h_key, needle, tech_name in HEADER_TECH_HINTS:
            val = headers.get(h_key, "").lower()
            if h_key in headers and (not needle or needle in val):
                detected_tech.add(tech_name)

        for tech in sorted(detected_tech):
            self.memory.record_fact(
                scope_id=scope_id,
                entity_type="domain",
                entity_value=host,
                attribute="observed_tech",
                value=tech,
                source="http_headers",
                artifact_id=artifact.artifact_id,
                multi_value=True,
            )
            self.memory.link_entities(
                scope_id=scope_id,
                src_type="domain",
                src_value=host,
                relation="runs_tech",
                dst_type="tech",
                dst_value=tech,
                source="http_headers",
                artifact_id=artifact.artifact_id,
            )
            facts += 1
            relations += 1

        return CollectorResult(
            ok=True,
            status="ok" if status_code > 0 else "no_data",
            collector="http_headers",
            target=host,
            scope_id=scope_id,
            artifact_id=artifact.artifact_id,
            facts_recorded=facts,
            relations_recorded=relations,
            data={
                "url": url,
                "status_code": status_code,
                "headers": headers,
                "detected_tech": sorted(detected_tech),
                "present_security_headers": present_sec_headers,
                "missing_security_headers": missing_sec_headers,
                "redirect_in_scope": redirect_in_scope,
            },
        )

    # ── Collector 5: Public CVE / Advisory Lookup ───────────────────

    def collect_cve_advisories(
        self,
        query: str,
        *,
        scope_id: str | None = None,
        related_entity_type: str | None = None,
        related_entity_value: str | None = None,
    ) -> CollectorResult:
        """Query public OSV/CVE advisories for a CVE ID or observed software component."""
        decision = self.scope_gate.check_cve_query(query, scope_id=scope_id)
        if not decision.allowed:
            return CollectorResult(
                ok=False,
                status="blocked_scope",
                collector="cve_advisories",
                target=decision.target,
                scope_id=decision.scope_id,
                error=decision.reason,
            )

        cleaned = decision.target
        resolved_scope = decision.scope_id or scope_id or "default"
        is_cve_id = bool(CVE_PATTERN.match(cleaned))

        try:
            if is_cve_id:
                endpoint = f"https://api.osv.dev/v1/vulns/{urllib.parse.quote(cleaned.upper())}"
                resp = self._http_fetch(endpoint, method="GET")
            else:
                endpoint = "https://api.osv.dev/v1/query"
                body = json.dumps({"package": {"name": cleaned}}).encode("utf-8")
                resp = self._http_fetch(
                    endpoint,
                    method="POST",
                    headers={"Content-Type": "application/json"},
                    body=body,
                )
            status_code = int(resp.get("status_code", 0))
            if status_code == 404:
                self.memory.record_unknown(
                    scope_id=resolved_scope,
                    entity_type="cve" if is_cve_id else "tech",
                    entity_value=cleaned,
                    attribute="advisory_record",
                    source=endpoint,
                    notes="Advisory source returned HTTP 404; status is unknown (not confirmed non-existent).",
                )
                return CollectorResult(
                    ok=True,
                    status="no_data",
                    collector="cve_advisories",
                    target=cleaned,
                    scope_id=resolved_scope,
                    data={"query": cleaned, "advisories": []},
                )
            if status_code >= 400 or status_code == 0:
                return CollectorResult(
                    ok=False,
                    status="error",
                    collector="cve_advisories",
                    target=cleaned,
                    scope_id=resolved_scope,
                    error=f"Advisory API HTTP {status_code}",
                )
            raw = json.loads(resp.get("body") or "{}")
        except Exception as exc:
            logger.exception("CVE advisory collector failed for %s", cleaned)
            return CollectorResult(
                ok=False,
                status="error",
                collector="cve_advisories",
                target=cleaned,
                scope_id=resolved_scope,
                error=f"{type(exc).__name__}: {exc}",
            )

        vulns = [raw] if is_cve_id and raw.get("id") else list(raw.get("vulns") or [])
        artifact = self.memory.record_artifact(
            scope_id=resolved_scope,
            collector="cve_advisories",
            target=cleaned,
            source=endpoint,
            payload={"query": cleaned, "vulns": vulns},
        )

        facts = 0
        relations = 0
        summarized: list[dict[str, Any]] = []

        for vuln in vulns:
            vid = str(vuln.get("id") or "").strip().upper()
            if not vid:
                continue
            summary = str(vuln.get("summary") or vuln.get("details") or "").strip()[
                :300
            ]
            severity = _extract_vuln_severity(vuln)
            summarized.append({"id": vid, "severity": severity, "summary": summary})

            if summary:
                self.memory.record_fact(
                    scope_id=resolved_scope,
                    entity_type="cve",
                    entity_value=vid,
                    attribute="summary",
                    value=summary,
                    source="osv",
                    artifact_id=artifact.artifact_id,
                )
                facts += 1
            if severity:
                self.memory.record_fact(
                    scope_id=resolved_scope,
                    entity_type="cve",
                    entity_value=vid,
                    attribute="severity",
                    value=severity,
                    source="osv",
                    artifact_id=artifact.artifact_id,
                )
                facts += 1

            if related_entity_type and related_entity_value:
                self.memory.link_entities(
                    scope_id=resolved_scope,
                    src_type=related_entity_type,
                    src_value=related_entity_value,
                    relation="affected_by_cve",
                    dst_type="cve",
                    dst_value=vid,
                    source="osv",
                    artifact_id=artifact.artifact_id,
                )
                relations += 1
            elif not is_cve_id:
                self.memory.link_entities(
                    scope_id=resolved_scope,
                    src_type="tech",
                    src_value=cleaned,
                    relation="affected_by_cve",
                    dst_type="cve",
                    dst_value=vid,
                    source="osv",
                    artifact_id=artifact.artifact_id,
                )
                relations += 1

        if not summarized:
            self.memory.record_unknown(
                scope_id=resolved_scope,
                entity_type="cve" if is_cve_id else "tech",
                entity_value=cleaned,
                attribute="advisory_record",
                source="osv",
                artifact_id=artifact.artifact_id,
            )
            return CollectorResult(
                ok=True,
                status="no_data",
                collector="cve_advisories",
                target=cleaned,
                scope_id=resolved_scope,
                artifact_id=artifact.artifact_id,
                data={"query": cleaned, "advisories": []},
            )

        return CollectorResult(
            ok=True,
            status="ok",
            collector="cve_advisories",
            target=cleaned,
            scope_id=resolved_scope,
            artifact_id=artifact.artifact_id,
            facts_recorded=facts,
            relations_recorded=relations,
            data={"query": cleaned, "advisories": summarized},
        )

    # ── Collector 6: Public GitHub Metadata Recon ───────────────────

    def collect_github_recon(self, org_or_repo: str) -> CollectorResult:
        """Collect public GitHub org/repo metadata for an explicitly in-scope target."""
        decision = self.scope_gate.check_github(org_or_repo)
        if not decision.allowed:
            return CollectorResult(
                ok=False,
                status="blocked_scope",
                collector="github_recon",
                target=decision.target,
                scope_id=decision.scope_id,
                error=decision.reason,
            )

        norm = decision.target
        scope_id = decision.scope_id or "default"
        is_repo = "/" in norm
        endpoint = (
            f"https://api.github.com/repos/{norm}"
            if is_repo
            else f"https://api.github.com/orgs/{norm}/repos?type=public&per_page=50"
        )

        try:
            resp = self._http_fetch(
                endpoint,
                method="GET",
                headers={"Accept": "application/vnd.github+json"},
            )
            status_code = int(resp.get("status_code", 0))
            if status_code >= 400 or status_code == 0:
                return CollectorResult(
                    ok=False,
                    status="error",
                    collector="github_recon",
                    target=norm,
                    scope_id=scope_id,
                    error=f"GitHub API HTTP {status_code}",
                )
            raw = json.loads(resp.get("body") or ("{}" if is_repo else "[]"))
        except Exception as exc:
            logger.exception("GitHub recon collector failed for %s", norm)
            return CollectorResult(
                ok=False,
                status="error",
                collector="github_recon",
                target=norm,
                scope_id=scope_id,
                error=f"{type(exc).__name__}: {exc}",
            )

        repos = (
            [raw]
            if is_repo and isinstance(raw, dict)
            else (raw if isinstance(raw, list) else [])
        )
        artifact = self.memory.record_artifact(
            scope_id=scope_id,
            collector="github_recon",
            target=norm,
            source=endpoint,
            payload=repos,
        )

        facts = 0
        relations = 0
        repo_summaries: list[dict[str, Any]] = []

        for repo in repos:
            if not isinstance(repo, dict):
                continue
            full_name = str(repo.get("full_name") or "").strip().lower()
            if not full_name:
                continue
            owner = full_name.split("/")[0]
            language = str(repo.get("language") or "").strip()
            homepage = str(repo.get("homepage") or "").strip()
            default_branch = str(repo.get("default_branch") or "").strip()

            repo_summaries.append(
                {
                    "full_name": full_name,
                    "language": language or None,
                    "homepage": homepage or None,
                    "default_branch": default_branch or None,
                    "archived": bool(repo.get("archived", False)),
                }
            )

            self.memory.link_entities(
                scope_id=scope_id,
                src_type="org",
                src_value=owner,
                relation="owns_repo",
                dst_type="repo",
                dst_value=full_name,
                source="github_api",
                artifact_id=artifact.artifact_id,
            )
            relations += 1

            if language:
                self.memory.record_fact(
                    scope_id=scope_id,
                    entity_type="repo",
                    entity_value=full_name,
                    attribute="primary_language",
                    value=language,
                    source="github_api",
                    artifact_id=artifact.artifact_id,
                )
                facts += 1

            if default_branch:
                self.memory.record_fact(
                    scope_id=scope_id,
                    entity_type="repo",
                    entity_value=full_name,
                    attribute="default_branch",
                    value=default_branch,
                    source="github_api",
                    artifact_id=artifact.artifact_id,
                )
                facts += 1

            if homepage:
                self.memory.record_fact(
                    scope_id=scope_id,
                    entity_type="repo",
                    entity_value=full_name,
                    attribute="homepage",
                    value=homepage,
                    source="github_api",
                    artifact_id=artifact.artifact_id,
                )
                facts += 1
                hp_host = _extract_host(homepage)
                if hp_host and self.scope_gate.check_host(hp_host).allowed:
                    self.memory.link_entities(
                        scope_id=scope_id,
                        src_type="repo",
                        src_value=full_name,
                        relation="references_domain",
                        dst_type="domain",
                        dst_value=hp_host,
                        source="github_api",
                        artifact_id=artifact.artifact_id,
                    )
                    relations += 1

        if not repo_summaries:
            self.memory.record_unknown(
                scope_id=scope_id,
                entity_type="repo" if is_repo else "org",
                entity_value=norm,
                attribute="github_repositories",
                source="github_api",
                artifact_id=artifact.artifact_id,
            )
            return CollectorResult(
                ok=True,
                status="no_data",
                collector="github_recon",
                target=norm,
                scope_id=scope_id,
                artifact_id=artifact.artifact_id,
                data={"target": norm, "repos": []},
            )

        return CollectorResult(
            ok=True,
            status="ok",
            collector="github_recon",
            target=norm,
            scope_id=scope_id,
            artifact_id=artifact.artifact_id,
            facts_recorded=facts,
            relations_recorded=relations,
            data={"target": norm, "repos": repo_summaries},
        )

    # ── DRIFT CognitiveArchitecture Lifecycle Hooks ─────────────────

    def format_prompt_snippet(self) -> str:
        """Compact, budget-safe prompt snippet (empty when no OSINT intel exists)."""
        counts = self.memory.get_summary_counts()
        total = (
            counts["observed"]
            + counts["conflicting"]
            + counts["unknown"]
            + counts["artifacts"]
        )
        if total == 0:
            return ""
        scopes = sorted(self.scope_gate.list_scope_ids())
        scope_text = ", ".join(scopes) if scopes else "none"
        return (
            "OSINT INTEL STATUS:\n"
            f"  scopes={scope_text} | observed={counts['observed']} "
            f"| conflicts={counts['conflicting']} | unknown={counts['unknown']} "
            f"| artifacts={counts['artifacts']} | relations={counts['relations']}\n"
            "  Rule: Cite artifact IDs for observed facts; report unrecorded fields as UNKNOWN; "
            "surface [CONFLICT] items rather than picking silently."
        )

    def cycle(self, context: Any) -> dict[str, Any]:
        """Consciousness-loop hook reporting intel state & conflicts to workspace."""
        counts = self.memory.get_summary_counts()
        summary = (
            f"osint cycle: observed={counts['observed']}, "
            f"conflicts={counts['conflicting']}, artifacts={counts['artifacts']}"
        )
        self.last_cycle_summary = summary
        try:
            from drift.core.global_workspace import get_workspace

            ws = get_workspace()
            salience = 0.7 if counts["conflicting"] > 0 else 0.35
            ws.submit(source="osint", content=summary, salience=salience)
        except Exception:
            logger.debug(
                "Global workspace unavailable during osint cycle", exc_info=True
            )
        self.last_cycle_ok = True
        return {"ok": True, "counts": counts, "summary": summary}

    # ── Command Handlers ────────────────────────────────────────────

    def cmd_scope(
        self, target: str, kind: str = "host", scope_id: str | None = None
    ) -> dict[str, Any]:
        return self.check_scope(target, kind=kind, scope_id=scope_id).to_dict()

    def cmd_query(
        self, entity_value: str, scope_id: str | None = None
    ) -> dict[str, Any]:
        return self.memory.query_entity(entity_value, scope_id=scope_id)

    def cmd_evidence(self, entity_value: str, scope_id: str | None = None) -> str:
        return self.memory.format_evidence_block(entity_value, scope_id=scope_id)


def _extract_rdap_registrar(payload: dict[str, Any]) -> str | None:
    for entity in payload.get("entities") or []:
        roles = [str(r).lower() for r in (entity.get("roles") or [])]
        if "registrar" not in roles:
            continue
        vcard = entity.get("vcardArray")
        if isinstance(vcard, list) and len(vcard) >= 2 and isinstance(vcard[1], list):
            for prop in vcard[1]:
                if isinstance(prop, list) and len(prop) >= 4 and prop[0] == "fn":
                    return str(prop[3]).strip()
        if entity.get("handle"):
            return str(entity["handle"]).strip()
    return None


def _extract_vuln_severity(vuln: dict[str, Any]) -> str | None:
    db_spec = vuln.get("database_specific") or {}
    if isinstance(db_spec, dict) and db_spec.get("severity"):
        return str(db_spec["severity"]).strip()
    severities = vuln.get("severity") or []
    if isinstance(severities, list) and severities:
        first = severities[0]
        if isinstance(first, dict):
            score = str(first.get("score") or "").strip()
            stype = str(first.get("type") or "").strip()
            if score:
                return f"{stype}:{score}" if stype else score
    return None


def _register() -> None:
    """Restart-safe self-registration into DRIFT's CognitiveArchitecture."""
    from drift.core.cognitive_architecture import (
        CognitiveArchitecture,
        CognitivePlugin,
    )

    arch = CognitiveArchitecture()
    existing = arch.get_plugin("osint")
    if existing is not None:
        if existing.instance_factory is None:
            existing.instance_factory = OSINTPlugin
        return

    arch.register(
        CognitivePlugin(
            name="osint",
            description="Scope-gated passive OSINT collectors and evidence-backed intel memory",
            module_path="drift.core.plugins.osint",
            instance_factory=OSINTPlugin,
            cycle_handler="cycle",
            cycle_frequency=1,
            cycle_priority=60,
            prompt_formatter="format_prompt_snippet",
            prompt_priority=65,
            prompt_section="analysis",
            commands={
                "osint_scope": "cmd_scope",
                "osint_dns": "collect_dns",
                "osint_rdap": "collect_whois_rdap",
                "osint_ct": "collect_cert_transparency",
                "osint_headers": "collect_http_headers",
                "osint_cve": "collect_cve_advisories",
                "osint_github": "collect_github_recon",
                "osint_query": "cmd_query",
                "osint_evidence": "cmd_evidence",
            },
        )
    )


_register()
