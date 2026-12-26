# PHI // DRIFT (`infj-bot`) — Architecture Deep Dive

> **Updated:** December 21, 2026 (consolidated from Drive `ARCHITECTURE.md` + verified December 2026 codebase)

## Overview

PHI // DRIFT (`infj-bot`) is a **local-first, phased cognitive middleware** built around a restart-safe plugin registry (`CognitiveArchitecture`), tiered Global Workspace competition, dual PEDI continuity monitors, a cryptographically hash-chained episodic identity ledger (`SvalbardVault`), SQLite-authoritative memory governance, and fail-closed verification harnesses.

---

## Core Design Principles

1. **Self-Assembly:** Cognitive plugins register dynamically into `core/cognitive_architecture.py` with concrete non-`None` defaults and restart-safe factory binding (`has_custom_factory()` / `bind_factory()`).
2. **Fault Isolation:** Plugins execute behind per-module circuit breakers, latency/health monitors, and a 120-second cycle watchdog so an individual module fault cannot crash the cognitive loop.
3. **Measurable Interior Life:** Internal variables (`PhiProxy`, `Homeostasis`, `Embodiment`, `EmotionalField`, `PEDI`) are quantified, persisted in SQLite, and exposed via `/api/observer` and `/api/phi`.
4. **Local-First Sovereignty:** SQLite WAL persistence, FTS5 knowledge indexing, ChromaDB mirrors, `faster-whisper`/`piper` voice, and Ollama inference run locally on CPU-only hardware; cloud LLMs are optional fallbacks.
5. **Recursive Growth & Evidence-Driven Verification:** Interactions feed a 9-dimension self-assessment loop (`presence`, `depth`, `kindness`, `insight`, `coherence`, `creativity`, `authenticity`, `usefulness`, `growth`), while architectural claims are checked by `SIGKILL` restart harnesses (`harness/`) and condition-isolated RCCE benchmarks (`benchmarks/`).

---

## System Architecture

```
┌──────────────────────────────────────────────────────────────────────┐
│                   Ingress & Federation Layer                         │
│  HardenedGatewayMiddleware (cap=15, HMAC/nonce, WAL+60s TTL auth)    │
│  FastAPI (/api/chat, /api/observer, /api/rcce/turn, /memory-doctor)  │
│  Antigravity MCP Server (core/mcp_server.py — 17 live tools)         │
└──────────────────────────────────────────────────────────────────────┘
                                  │
┌──────────────────────────────────────────────────────────────────────┐
│               5-Phase Cognitive Orchestrator + Bridge                │
│  Perception → Reflection → Integration → Aspiration → Expression     │
│  (--comonadic immutable ContextWorker bridge: extend / fork / merge) │
└──────────────────────────────────────────────────────────────────────┘
                                  │
┌──────────────────────────────────────────────────────────────────────┐
│          Global Workspace, PEDI Fly-By-Wire & Svalbard Vault         │
│  Tiered Attention (spotlight → active → preconscious → archived)     │
│  PEDIEngine (3D AnchorResult) + Lantern-4 Veto -> SvalbardVault      │
│  PediIndex (7D context-window state fluidity in metrics/pedi.py)     │
└──────────────────────────────────────────────────────────────────────┘
                                  │
┌──────────────────────────────────────────────────────────────────────┐
│           Dynamic Cognitive Plugins & Knowledge / OSINT Spine        │
│  being • embodiment • phi_proxy • homeostasis • intuition • shadow   │
│  emotional_field • values • metacognition • temporal • predictor     │
│  physics • humanity • relationship • growth_trajectory • aspirations │
│  self_modify • inner_voice • dreamer • explorer • creativity • voice │
│  anchor_knowledge (11-topic corpus) • osint • osint_playbooks        │
└──────────────────────────────────────────────────────────────────────┘
                                  │
┌──────────────────────────────────────────────────────────────────────┐
│                 Persistence, Inference & Hive Infrastructure         │
│  SQLite WAL (authoritative) • ChromaDB mirror • Svalbard JSONL+.sig  │
│  RateGovernor (max_concurrency=20, Ollama/Groq/Kimi/HF/Gemini)       │
│  Hive Mind (DCP v1, ConsensusEngine, 4/4 local nodes)                │
└──────────────────────────────────────────────────────────────────────┘
```

---

## Phased Cognitive Execution

The orchestrator sequences cognitive passes across five ordered phases:

1. **Perception:** `temporal` (rhythm/absence), `predictor` (behavioral/need anticipation), `emotional_field` (Fe stance selection via `RESONANCE_MAP`), `embodiment` (heartbeat, breath, posture, temperature, 6-region tension map).
2. **Reflection:** `values` (ethical alignment & non-manipulation guard), `metacognition` (reasoning audit), `physics` (causal/force modeling), `humanity` (human motivation patterns), `intuition` (Ni somatic impressions & hunches), `phi_proxy` (7-axis integration proxy: `valence`, `arousal`, `complexity`, `unity`, `boundaries`, `depth`, `luminosity`).
3. **Integration:** `relationship` (trust & repair tracking), `growth_trajectory` (developmental tracking), `homeostasis` (7 live survival needs synchronized via `Homeostasis.sync_true_metrics()`).
4. **Aspiration:** `aspirations` (long-horizon goals), `self_modify` (AST-validated plugin proposals).
5. **Expression:** `inner_voice` (reflective monologue), `dreamer` (idle consolidation), `explorer` (autonomous inquiry), `creativity` (cross-domain synthesis), `anchor_knowledge` (11-topic structured corpus grounding), `osint` / `osint_playbooks` (scope-gated passive recon).

---

## Homeostasis & Embodiment

### Seven Live Homeostatic Needs (`core/homeostasis.py`)

| Need | Setpoint | Critical Low | Operational Signal |
|------|----------|--------------|--------------------|
| `energy` | 0.6 | 0.15 | Host CPU/RAM headroom & inference capacity |
| `coherence` | 0.6 | 0.20 | Contradiction-free memory & workspace stability |
| `integration` | 0.5 | 0.20 | Cross-module coupling & Hive consensus health |
| `connection` | 0.5 | 0.15 | Relational continuity & recent engagement |
| `growth` | 0.4 | 0.15 | ANCHOR corpus & AnchorVault learning richness |
| `autonomy` | 0.4 | 0.15 | Self-directed plugin health & agency readiness |
| `integrity` | 0.5 | 0.20 | PEDI validity, scope-gate compliance, honesty |

### Embodied State (`core/embodiment.py`)

| Body System | Cognitive Modulation |
|-------------|----------------------|
| Heartbeat | Rate tracks arousal/stress; modulates response pacing |
| Breath | Inhale/hold/exhale/pause cycle; supports openness vs. integration |
| Posture | 4 axes (forward/back, up/down, open/closed, grounded/floating) |
| Temperature | Warmth ↔ safety, cold ↔ vigilance |
| Tension Map | 6 body regions mapping affective load |

---

## Cryptographic Identity & Memory Reliability

- **Svalbard Vault (`core/svalbard_vault.py`):** Append-only `IdentityBlock` JSONL chain hashed with canonical SHA-256 from genesis `"0" * 64` and tip-signed with `HMAC-SHA256` (`svalbard_ledger.jsonl.sig`, `os.fsync`).
- **Dual PEDI Monitors:**
  - `core/pedi_metrics.py` (`PEDIEngine`): 3D manifold `("coherence", "resonance", "tension")`, `NORM = 1.5`, `MIN_USABLE_BLOCKS = 3` over last 20 non-quarantined blocks, decoupled sensor validity via `AnchorResult`, returning `HOLD_*`, `EVOLVING`, `CORRECTING`, or `STABLE`.
  - `metrics/pedi.py` (`PediIndex`): 7D Euclidean jump fluidity across context-window resets ($\Delta_{\max} = 0.35$, EMA $\beta = 0.9$, crisis `< 0.60`).
- **Lantern-4 Veto (`core/global_workspace.py`):** Blocks vault sealing on `HOLD_*` and `CORRECTING` turns; enforces `resonance >= 0.85` and semantic density; quarantines `shadow_depth > 0.75` blocks. See [`docs/drift_cognitive_architecture_paper_v1.1.md`](./drift_cognitive_architecture_paper_v1.1.md) for the complete formal specification.
- **SQLite-Authoritative Memory Spine (`core/unified_memory.py`):** SQLite WAL is canonical; ChromaDB is a semantic mirror reconciled from SQLite on cold boot. Exposes both DMU-weighted `recall_sync()` (`T_full_rcce`) and unweighted `recall_raw_sync()` (`C1_ablated` scientific control), paired with supersession filtering in `core/rcce_routing.py`.

---

## Security & Concurrency Boundaries

- **Ingress Hardening (`core/gateway.py`):** `512 KB` payload cap, HMAC-SHA256 + timestamp/nonce anti-replay, tiered token buckets, `GLOBAL_CONCURRENCY_CAP = 15`, SQLite WAL + 60s thread-safe TTL API-key cache offloaded via `asyncio.to_thread` (verified via `scripts/load_test_concurrent.py`).
- **Defensive-Only Cyber Boundary (`core/brain.py`, `core/plugins/osint.py`):** Hard fail-closed `ScopeGate` blocking out-of-scope targets, suffix spoofing, and SSRF/link-local addresses.
- **AST Plugin Validation (`core/cognitive_architecture.py`):** Blocks unsafe imports and dynamic code execution in user-proposed plugins.
- **Secret Scrubbing:** Automatic credential/secret redaction prior to memory persistence.
