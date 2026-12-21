# Scope-Gated Passive OSINT & Defensive Reconnaissance

## 1. Authorization & Fail-Closed ScopeGate
Passive reconnaissance in INFJ-Bot (`core/plugins/osint.py`, `core/plugins/osint_playbooks.py`) is strictly fail-closed:
- Every target must match an explicit authorized scope before collection runs.
- Suffix-spoofing (e.g., `evil-acme.io` vs. `acme.io`), private/link-local SSRF addresses, and out-of-scope pivots are blocked with exit code `2` (`blocked_scope`).

## 2. Passive Signal Collection Layers
- **Certificate Transparency (`crt.sh`):** Discovers subdomains and shadow environments without touching target servers.
- **DNS, SPF, PTR & RDAP:** Maps `A`/`AAAA`/`MX`/`NS`/`TXT` records, extracts SPF `ip4:`/`ip6:` hints, and identifies authoritative CIDR blocks and ASNs.
- **Historical & Infrastructure Indexes:** Correlates IP history, reverse IP, SSL certificate CNs, and BGP/ASN footprints across Shodan, Censys, Hurricane Electric BGP, ViewDNS, and AlienVault OTX.
- **Document Metadata Hygiene (`ExifTool`):** Audits public PDFs and images for leaked authors, internal paths, software versions, and GPS coordinates.

## 3. Four Epistemic Intelligence States
Every collected finding is stored in evidence-backed intel memory with one of four explicit epistemic states:
1. `observed` — directly supported by a timestamped passive source artifact.
2. `conflicting` — two sources disagree and require human verification.
3. `unknown` — queried with no corroborating evidence (never guessed).
4. `retired` — superseded by newer verified evidence with full provenance preserved.

## 4. BLUF Reporting & Sealed Dossiers
Findings are exported as Obsidian-ready Bottom Line Up Front (BLUF) Markdown reports and sealed JSON dossiers accompanied by `SHA256SUMS` manifests.
