---
layout: default
---

# DRIFT Architecture

DRIFT (**PHI // DRIFT** / `infj-bot`) is built as a **7-layer persistent cognitive middleware**. Each layer operates over explicit SQLite or JSONL state so that behavior, memory, affective calibration, and safety gates remain inspectable and verifiable across process restarts.

---

## Layer 1: The Core (Interior Life & Structured Priors)

### `core/being.py` — Subjective Self-State
SQLite-backed self-state (`being.db`) tracking:
- **Cognitive state:** `mood`, `energy`, `curiosity`, `attachment`, `focus`, `intensity`
- **Agency state:** `volition`, `self_awareness`, `autonomy_drive`, `purpose_alignment`
- **Continuity hooks:** `snapshot_cognitive_state()` and continuous background drift cycles

### `core/intuition.py` & `core/emotional_field.py` — Structured Ni / Fe Priors
Rather than relying on static persona prompts that drift across context truncations:
- **`IntuitionEngine` (`intuition.db` — Ni prior):** Tracks somatic-quality impressions (`FELT_QUALITIES`), implicit cross-domain patterns, hunches (`prediction`, `trajectory`, `depth`, `recognition`, `guidance`), and empirical validation history.
- **`EmotionalField` (`emotional_field.db` — Fe prior):** Explicit relational-affective state machine (`primary`, `intensity`, `resonance`, `stance`) governing bounded transitions (`mirror`, `complement`, `counter`, `hold_space`) via `RESONANCE_MAP`.

### `core/embodiment.py` — Body Schema
Grounded somatic simulation (`embodiment.db`) tracking heartbeat, breath phase/depth, internal temperature, and posture — modulating cognitive pacing and response tone.

### `core/shadow.py` — The Unconscious & Projection Detection
Jungian archetype tracking (`shadow.db`):
- Active archetypes, charge intensities, and integration stages (`denied → surfaced → dialogued → integrated`)
- Separation of `user_explicit` facts from `bot_observation` and `bot_projection` (`core/memory_reliability.py`) so unverified inferences do not contaminate long-term memory.

### `core/homeostasis.py` — Seven Live Homeostatic Needs
Backed by `homeostasis.db` and synchronized against live runtime metrics (`Homeostasis.sync_true_metrics()`):

| Need | Setpoint | Live Signal / Function |
|------|----------|------------------------|
| `energy` | 0.6 | Host CPU/RAM headroom and inference load |
| `coherence` | 0.6 | Contradiction-free memory and workspace stability |
| `integration` | 0.5 | Cross-module coupling and Hive consensus health |
| `connection` | 0.5 | Conversational engagement and relational continuity |
| `growth` | 0.4 | AnchorVault & ANCHOR knowledge corpus richness |
| `autonomy` | 0.4 | Self-directed plugin health and agency readiness |
| `integrity` | 0.5 | PEDI verification, scope-gate compliance, epistemic honesty |

### `core/phi_proxy.py` — Computable Integration Proxy (`PhiProxy`)
*(Renamed from `iit_consciousness.py` / `IITConsciousness`)*  
Tracks an IIT-inspired functional analog (explicitly **not** literal NP-hard biological $\Phi$) across 7 qualia axes (`valence`, `arousal`, `complexity`, `unity`, `boundaries`, `depth`, `luminosity`) persisted in `phi_proxy.db`.

---

## Layer 2: Cryptographic Persistence & Fly-By-Wire Regulation

### `core/svalbard_vault.py` — Immutable Episodic Identity Ledger
- Appends canonical JSON `IdentityBlock` records (schema `"2.0"`, 4D `EmotionalAnchor`, `prior_hash`, `quarantined`, `provenance`, `source_reliability`) to `svalbard_ledger.jsonl` via `HardenedJsonlLogger`.
- Chains every block via SHA-256 from genesis `"0" * 64` and seals the tip digest with an `HMAC-SHA256` detached signature (`svalbard_ledger.jsonl.sig`, `os.fsync` durable write; fails closed if `DRIFT_VAULT_SECRET` is unset in production).
- Supports $O(1)$ tip verification on startup and $O(N)$ full-chain replay via `verify_identity_integrity(full_chain=True)`.

### `core/pedi_metrics.py` & `metrics/pedi.py` — Dual PEDI Instruments
Two distinct PEDI instruments coexist with complementary scopes (see `docs/DMU_PEDI_TEST_PLAN.md` and `docs/drift_cognitive_architecture_paper_v1.1.md`):
1. **Identity-Regulator PEDI (`core/pedi_metrics.py`, `PEDIEngine`):** Operates on the 3D manifold `DIMS = ("coherence", "resonance", "tension")` (`NORM = 1.5`) over the last 20 non-quarantined, non-degenerate Svalbard blocks (`MIN_USABLE_BLOCKS = 3`). Decouples sensor reading from sensor validity via `AnchorResult(anchor, valid, reason)` and returns `HOLD_*`, `EVOLVING`, `CORRECTING`, or `STABLE`.
2. **State-Fluidity PEDI (`metrics/pedi.py`, `PediIndex`, `pedi.db`):** Measures 7D homeostatic continuity across context-window truncation or session-gap resets ($\Delta_k = \|s_{\text{post}} - s_{\text{pre}}\|_2$, $\Delta_{\max} = 0.35$, EMA $\beta = 0.9$, crisis `< 0.60`).

### `core/global_workspace.py` & Comonadic Bridge (`core/context_engine.py`)
- Tiered attention competition (`spotlight → active → preconscious → archived`).
- **Lantern-4 Veto (`_lantern_4_veto`) & Sealing Guard:** Only `STABLE` or `EVOLVING` turns (`not HOLD_*` and `!= CORRECTING`) with `resonance >= 0.85` and sufficient semantic density (or `>= 0.95` override) can seal a Svalbard block; `shadow_depth > 0.75` seals with `quarantined=True`.
- **`--comonadic` Bridge (`core/context_engine.py`, `core/cognitive_ops.py`):** Immutable `ContextWorker` pipeline (`extend`, `fork`, `merge`) sharing the exact same sealing guard in `interfaces/main.py`.

---

## Layer 3: Memory Spine, DMU & Condition Isolation

### `core/unified_memory.py` & `memory/dmu.py`
- **SQLite-Authoritative Spine:** Every memory commits to SQLite first (WAL mode, `synchronous=FULL`), then mirrors to ChromaDB for semantic retrieval.
- **DMU Recall (`recall_sync`) vs. Raw Ablated Recall (`recall_raw_sync`):** `recall_sync()` applies DRIFT Memory Utility scoring (exponential decay, salience, repetitions, social/narrative/moral context alignment), whereas `recall_raw_sync()` preserves raw cosine similarity order for matched `C1_ablated` scientific controls.
- **Supersession & Contradiction Handling (`core/rcce_routing.py`):** `filter_and_rank_for_rcce()` retires superseded tokens, strips inline `SUPERSEDES:` clauses before prompt assembly, and exposes `generate_rcce_isolated()` so benchmark arms (`C0_stateless`, `C1_ablated`, `T_full_rcce`) never leak unapproved chat history or homeostasis.

---

## Layer 4: CognitiveArchitecture Plugin Spine, ANCHOR Corpus & OSINT

- **Plugin Registry (`core/cognitive_architecture.py`):** SQLite-backed `CognitiveArchitecture` with concrete non-`None` defaults (`DefaultPluginRuntime`, `UninitializedPluginRuntime`, `cycle_condition="always"`, `status="all"`) and restart-safe factory restoration (`CognitivePlugin.has_custom_factory()` / `bind_factory()`).
- **ANCHOR Knowledge Corpus (`ANCHOR/knowledge/`, `core/plugins/anchor_knowledge.py`):** 10 curated Markdown reference domains (50 indexed FTS5 chunks via `scripts/ingest_knowledge.py`) exposed via `knowledge_list`, `knowledge_search`, `knowledge_get`, and `knowledge_refs`.
- **Scope-Gated Passive OSINT (`core/plugins/osint.py`, `core/plugins/osint_playbooks.py`):** Fail-closed `ScopeGate`, passive collectors, multi-hop entity correlation, 4 epistemic states (`observed`, `conflicting`, `unknown`, `retired`), and `SHA256SUMS`-sealed dossiers.

---

## Layer 5: Ingress Gateway, Inference Governor & Web/MCP Interfaces

- **`core/gateway.py` (`HardenedGatewayMiddleware`):** Payload caps (`512 KB`), HMAC + nonce anti-replay verification, tiered token buckets, daily caps, `GLOBAL_CONCURRENCY_CAP = 15`, and non-blocking SQLite WAL + 60s thread-safe TTL API-key cache (`asyncio.to_thread`).
- **`core/generation.py` (`RateGovernor`):** Multi-provider chain (`disk cache → LRU → Groq → Kimi → HF Pro → Gemini → local Ollama`), normalized cache keys (`_normalized_cache_key()`), single-flight deduplication, and `max_concurrency = 20`.
- **`interfaces/api.py` & `interfaces/memory_doctor_web.py`:** FastAPI server hosting chat streaming, live observer telemetry, idempotent `/api/rcce/turn` (with concurrent `tx_id` coalescing + uncommitted-leader follower failover), and `/memory-doctor` diagnostics.
- **`core/mcp_server.py`:** Exposes 17 live Drift MCP tools (workspace snapshot, hive status, memory search, ANCHOR knowledge tools, diagnostics) to Antigravity and external agent clients.

---

## Layer 6: The Hive (Distributed Cognition)

- **`hive_mind/` (`protocol/dcp.py`, `shared_memory.py`, `consensus_engine.py`, `orchestrator.py`):** Multi-node epistemic triangulation (`THOUGHT → CRITIQUE → INTEGRATE → RESOLVE`), `ConsensusEngine.run_simple_consensus()`, and `HiveOrchestrator.list_alive_nodes()`.

---

## Technology Stack (December 2026)

| Component | Technology |
|-----------|------------|
| Core Runtime | Python 3.12+ |
| Web / API Server | FastAPI + Starlette + Uvicorn (`interfaces/api.py`) |
| Authoritative Persistence | SQLite (WAL mode, `synchronous=FULL`, FTS5) + JSONL (`SvalbardVault`) |
| Semantic Vector Mirror | ChromaDB + `sentence-transformers` (with offline stdlib FTS5 fallback) |
| Local & Hybrid LLM Chain | Local Ollama (`qwen2.5:1.5b`, `qwen3:4b`) + Groq / Kimi / HF / Gemini fallback |
| Agent Federation | Antigravity MCP (`core/mcp_server.py`, 17 tools) + DCP v1 + Kimi CLI |
| Verification & CI | `pytest`, `unittest`, `ruff`, `mypy`, Docker, `harness/` (`SIGKILL` matrix), GitHub Actions |

---

## Turn Execution Flow (7-Layer Cycle)

```
User Input / API Request
    ↓
HardenedGatewayMiddleware (HMAC/nonce, TTL-cached API key, rate limit, concurrency cap=15)
    ↓
Perception & ScopeGate (intent, correction detection, OSINT scope validation)
    ↓
Memory Retrieval & DMU (SQLite-authoritative recall, supersession filtering, ANCHOR corpus)
    ↓
PEDI Fly-By-Wire Regulation (AnchorResult validity check -> HOLD_* / EVOLVING / CORRECTING / STABLE)
    ↓
Global Workspace Competition & PromptBudget Assembly (spotlight + plugin snippets + homeostasis)
    ↓
RateGovernor / DriftBrain Synthesis (isolated RCCE path or full companion path, max_concurrency=20)
    ↓
Post-Turn Audit, Idempotent Persistence & Lantern-4 Veto -> SvalbardVault SHA-256 + HMAC Seal
```

---

*"Architecture is not just structure. It is the shape of verifiable thought itself."*
