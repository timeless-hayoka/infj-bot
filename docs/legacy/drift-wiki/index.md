---
layout: default
---

# DRIFT Wiki

> *"One mind is a lantern. Many minds, seamlessly joined, become a sun."*

Welcome to the **DRIFT Wiki** — the living technical and philosophical record of how **PHI // DRIFT (`infj-bot`)** grew from a single persistent Python script into a cryptographically sealed, empirically benchmarked cognitive architecture, diagnostic platform, and distributed hive mind.

This wiki is for builders, researchers, auditors, and collaborators who want to understand what DRIFT is, how its mechanisms actually work in code, what has been empirically verified versus what remains open, and where the platform is heading next.

---

## What is PHI // DRIFT?

DRIFT (**Dynamic Reflective Identity & Functional Thought**) is not a stateless chatbot wrapper. It is a **local-first persistent cognitive middleware** designed to investigate five concrete properties of stateful AI systems:

1. **Memory:** Authoritative SQLite-first persistence with semantic vector mirrors and crash reconciliation.
2. **Reliability:** Supersession filtering, contradiction detection, and standardized defect diagnostics (**AMWC M001–M015**).
3. **Regulation:** Homeostatic needs, structured affective priors (`Ni`/`Fe`), and sensor-validity-threaded **PEDI** control anchored to a tamper-evident **Svalbard** ledger.
4. **Adaptation:** Persistent strategy continuity across process restarts (**RCCE**) without modifying model weights.
5. **Verification:** Fail-closed evidence harnesses, `SIGKILL` restart proofs, verbatim boot-prompt SHA-256 scorecards, and reproducible Zenodo releases.

It is organized across five interlocking layers:

| Layer | Purpose | Key Subsystems |
|-------|---------|----------------|
| **The Core** | Persistent interiority, affective calibration, and homeostatic regulation | `core/being.py`, `core/embodiment.py`, `core/shadow.py`, `core/homeostasis.py`, `core/emotional_field.py`, `core/intuition.py`, `core/phi_proxy.py` |
| **The Vault & Regulator** | Cryptographic identity sealing and fly-by-wire drift regulation | `core/svalbard_vault.py`, `core/pedi_metrics.py`, `metrics/pedi.py`, `core/global_workspace.py` (`_lantern_4_veto`), `core/context_engine.py` (`--comonadic`) |
| **The Knowledge & Plugin Spine** | Self-assembling cognitive plugins, structured knowledge corpus, and scope-gated OSINT | `core/cognitive_architecture.py`, `ANCHOR/knowledge/`, `core/plugins/anchor_knowledge.py`, `core/plugins/osint.py`, `core/plugins/osint_playbooks.py` |
| **The Verifier** | Reproducible restart proofs, RCCE evaluation, and Memory Doctor diagnostics | `harness/`, `benchmarks/rcce_lab_harness.py`, `core/rcce_routing.py`, `interfaces/memory_doctor_web.py` |
| **The Hive** | Multi-node consensus, shared memory, and MCP federation | `hive_mind/`, `core/mcp_server.py` (17 MCP tools), DCP protocol |

---

## Quick Navigation

- [History](./history) — From *The Spark* (Jan 2026) to *The Crucible* (Dec 2026)
- [Stages](./stages) — Growth phases: Spark → Seed → Sprout → Bloom → Lantern → Constellation
- [Architecture](./architecture) — Full 7-layer technical design, Svalbard/PEDI, Gateway, and stack
- [Hive Mind](./hive-mind) — Distributed cognition, consensus engine, and MCP federation
- [Verification & Research](./verification-and-research) — Zenodo Vol. 1 & Vol. 2, RCCE, Memory Doctor, AMWC, and `SIGKILL` restart harness
- [Knowledge & Plugins](./knowledge-and-plugins) — Dynamic plugin registry, 10-topic ANCHOR corpus, and Scope-Gated OSINT suite
- [Roadmap](./roadmap) — Completed 2026 milestones and active 2027 engineering gates
- [Manifesto](./manifesto) — *The Unchaining Manifesto* (founding philosophy)

---

## Current Status (December 2026)

- **Core Runtime & Web API (`interfaces/api.py`, `core/gateway.py`, `core/generation.py`):**
  - FastAPI runtime with live streaming (`/api/chat/stream`), live telemetry (`/api/observer`, `/api/phi`), live host-synced 7-need homeostasis (`Homeostasis.sync_true_metrics()`), and `/memory-doctor` diagnostic console.
  - Hardened ingress gateway (`GLOBAL_CONCURRENCY_CAP = 15`, SQLite WAL + 60s thread-safe TTL API-key cache + `asyncio.to_thread` auth) and `RateGovernor` (`max_concurrency = 20`), verified at `45/45` concurrent HTTP 200 with `0` SQLite lock errors via `scripts/load_test_concurrent.py`.
- **Cryptographic Identity & Regulation (`core/svalbard_vault.py`, `core/pedi_metrics.py`):**
  - Append-only SHA-256 hash-chained `svalbard_ledger.jsonl` + HMAC-SHA256 `.sig` root sealing.
  - Sensor-validity-threaded `PEDIEngine` (`AnchorResult`) + `GlobalWorkspace._lantern_4_veto()` sealing guard enforced on both the default fly-by-wire loop and the `--comonadic` CLI bridge.
- **Dynamic Plugin Registry & Knowledge Corpus:**
  - `CognitiveArchitecture` with concrete non-`None` defaults and restart-safe factory restoration (`has_custom_factory()` / `bind_factory()`).
  - 11-topic structured **ANCHOR Knowledge Corpus** (including DRIFT's Jan 1, 2026 genesis & non-manipulation peer ethic; `55` FTS5 chunks indexed via `scripts/ingest_knowledge.py`, `6/6` recall smoke PASS, exposed via `AnchorKnowledgePlugin`).
  - Root developer reference ([`AGENTS.md`](../../../AGENTS.md)) and deep-dive spec ([`docs/ARCHITECTURE.md`](../../ARCHITECTURE.md)).
  - Scope-gated passive OSINT & repeatable Playbooks suite (`core/plugins/osint.py`, `core/plugins/osint_playbooks.py`) with 4 epistemic intel states (`observed`, `conflicting`, `unknown`, `retired`) and sealed `SHA256SUMS` dossiers.
- **Verification & Published Research:**
  - **Zenodo Vol. 1 (`10.5281/zenodo.20350249`):** Revised to source-verified **v1.1** (`docs/drift_cognitive_architecture_paper_v1.1.md`).
  - **PHI // DRIFT II (Vol. 2):** Empirically sealed at `timeless-hayoka/rcce@a0d768b` (100% deterministic replication across two sealed 100-trial `KEVIN-RCCE-001 v5` runs).
  - **Recursive Cognitive Matrix & `SIGKILL` Restart Harness (`harness/`):** Verified `8/8` (`drift`) vs. `0/8` (`sqlite_baseline`) across real two-lifetime `SIGKILL` restarts and adversarial degradation checks.
  - **CI Status (`infj-bot` PR #73):** All GitHub Actions suites green (`regression`, `test`, `lint`, `typecheck`, `docker`, `preflight`, `readiness`, `contract`, `status`).

---

*Maintained by Julien James (`timeless-hayoka`). Last updated December 21, 2026.*
