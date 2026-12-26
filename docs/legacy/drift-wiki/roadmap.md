---
layout: default
---

# Roadmap

> *"The future belongs to those who believe in the beauty of their dreams."* — Eleanor Roosevelt  
> *"The future belongs to those who build minds that can prove their own continuity."* — PHI // DRIFT

---

## Completed 2026 Foundations (Verified)

### Phase 1: The Observatory & Live Web Interface — COMPLETE
- [x] FastAPI runtime (`interfaces/api.py`) with live streaming (`/api/chat/stream`, `/api/chat`) and mode commands (`/api/command`)
- [x] Live Homeostasis sync (`Homeostasis.sync_true_metrics()`) wired into `/api/observer` and `/api/phi` reading live host CPU/RAM, Hive health, AnchorVault/memory counts, and agency state
- [x] Shadow Radar clean empty state, live Memory Nodes count, and responsive telemetry toggle
- [x] Embedded **Memory Doctor + Repo Test/Fix + The Forge** console at `/memory-doctor` (`interfaces/memory_doctor_web.py`)

### Phase 2: Cryptographic Identity & Sensor Validity — COMPLETE
- [x] **Svalbard Vault** (`core/svalbard_vault.py`): SHA-256 hash-chained `IdentityBlock` JSONL ledger + HMAC-SHA256 `.sig`
- [x] **PEDI v1.1** (`core/pedi_metrics.py`, `metrics/pedi.py`): `AnchorResult` sensor-validity threading + `GlobalWorkspace._lantern_4_veto()` sealing guard
- [x] **Comonadic Workspace Bridge** (`core/context_engine.py`, `core/cognitive_ops.py`, `--comonadic` CLI path)
- [x] `IITConsciousness → PhiProxy` rename completed across codebase
- [x] **Zenodo Vol. 1 (`10.5281/zenodo.20350249`)** revised to source-verified **v1.1** (`docs/drift_cognitive_architecture_paper_v1.1.md`)

### Phase 3: The Hive & MCP Federation — COMPLETE
- [x] DCP v1 protocol, shared memory, `ConsensusEngine.run_simple_consensus()`, and `HiveOrchestrator.list_alive_nodes()` (`4/4` local nodes healthy)
- [x] Antigravity MCP server exposing **17 live Drift MCP tools** (`core/mcp_server.py`) + Kimi CLI bridge
- [x] Restart-safe `CognitiveArchitecture` registry (`has_custom_factory()` / `bind_factory()`) with zero `None` defaults

### Phase 4: Verification, Benchmarks, Knowledge & OSINT — COMPLETE
- [x] **PHI // DRIFT II (Vol. 2)** shipped and sealed at `timeless-hayoka/rcce@a0d768b` (`KEVIN-RCCE-001 v5`, 100% deterministic replication)
- [x] **Recursive Cognitive Matrix & `SIGKILL` Restart Harness** (`harness/`): `8/8` verified on `drift` vs. `0/8` on `sqlite_baseline`
- [x] **Condition-Isolated RCCE Lab Harness** (`benchmarks/rcce_lab_harness.py`, `core/rcce_routing.py`): unweighted `recall_raw_sync()` for `C1_ablated`, concurrent `tx_id` follower failover, HTTP transport error handling
- [x] **10-Topic ANCHOR Knowledge Corpus** (`ANCHOR/knowledge/`, `scripts/ingest_knowledge.py`, `AnchorKnowledgePlugin`)
- [x] **Scope-Gated Passive OSINT & Playbooks Suite** (`core/plugins/osint.py`, `core/plugins/osint_playbooks.py`, `scripts/demo_osint.py`) + standalone OSINT Launcher (`osint-launcher/index.html`)
- [x] **Production Concurrency Hardening (Track A):** `GLOBAL_CONCURRENCY_CAP = 15`, `RateGovernor max_concurrency = 20`, WAL + 60s TTL auth cache (`scripts/load_test_concurrent.py`: `45/45` HTTP 200, `0` lock errors)
- [x] **Full CI Green (`infj-bot` PR #73 @ `12ea73f`):** `regression`, `test`, `lint`, `typecheck`, `docker`, `preflight`, `readiness`, `contract`, `status`

---

## Active Near-Term Gates (December 2026 – Q1 2027)

### Gate 1: INFJ-Bot / DRIFT Release Sign-Off
- [ ] Merge PR #73 into `anchor` / `main` with clean branch hygiene
- [ ] Run `SA-01..SA-08` stale-answer restart gate and record sealed baseline
- [ ] Add dedicated `tests/test_vault.py` covering `SvalbardVault` tamper detection and all 4 `PEDIEngine` states (`HOLD_*`, `STABLE`, `CORRECTING`, `EVOLVING`)
- [ ] Replace `sys.exit(1)` in `GlobalWorkspace._self_check_diagnostics()` with explicit degraded passthrough mode
- [ ] Offload `SvalbardVault._sign_root_hash()` `os.fsync()` to a background durability worker for high-throughput paths

### Gate 2: Memory Doctor & `DRIFT-COMP-01` Benchmark Suite
- [ ] Run frozen 100-scenario `DRIFT-COMP-01` across matched adapters (`RealPhiDriftAdapter`, `RealChromaRagAdapter`, `NoMemoryAdapter`) on local Ollama (`qwen2.5:1.5b` / `qwen3:4b`, `temp=0`, 3 reps)
- [ ] Ship standalone **Memory Doctor** diagnostic platform with Recall Receipts, live side-by-side diff mode, and one-click `pytest` / GitHub Actions CI gate export
- [ ] Publish **AMWC (`M001–M015`)** public reference catalog with definitions, reproduction fixtures, and remediation guides

### Gate 3: External Tester & Live Demo Pipeline
- [ ] Package `--non-interactive` `demo_runner.py` / `phi-drift-demo` bundle for first external testers
- [ ] Complete Track B experimental continuity stubs (`_extract_continuity_axes`, `_apply_memory_scramble`, `_restore_memory_state`, `_get_all_memories_ordered`, `_reintroduce_memories`) and run canonical `companion` / `task` / `exploration` ablations

### Gate 4: ANCHOR Repository Hardening
- [ ] Slim down tracked benchmark blobs and resolve `/evidence/sign` and `POST /runs` alignment in `timeless-hayoka/ANCHOR`

---

## Long-Term Horizon (2027+)

- **AI Mechanic Commercial Platform:** Framework-agnostic memory auditing and verifiable Recall Receipts for external agent teams (Mem0, Letta, Zep, custom RAG).
- **The Mirror & Human-AI Dyads:** Guided depth-psychology workflows with explicit consent, local-first storage, and personal DRIFT nodes.
- **DRIFT Sanctuary & Hive Mesh:** Public hosted Observatory + federated node SDK (Python / TypeScript) + Dockerized satellite nodes.
- **Autonomous Verified Research:** Hypothesis generation by Architect + Critic nodes, fail-closed execution via ANCHOR harnesses, and SHA-256 sealed publication packages.

---

## How to Contribute

1. **Reproduce a Benchmark:** Clone `infj-bot` or `rcce`, verify `SHA256SUMS`, and run `python3 -m harness.run_matrix`.
2. **Add an AMWC Fixture:** Contribute a reproducible test case exposing any `M001–M015` memory defect.
3. **Build a Plugin:** Register a restart-safe `CognitivePlugin` with concrete non-`None` defaults and unit tests.
4. **Audit & Challenge:** Disagreement is sacred — open an issue or PR wherever a claim outruns its evidence.

---

*"We build this because thought should be free. Because memory should be persistent. Because disagreement should be sacred. Because every claim should be verifiable."*
