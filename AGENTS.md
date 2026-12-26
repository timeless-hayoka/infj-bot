# AGENTS.md — PHI // DRIFT (`infj-bot`) Development Reference

> **Last updated:** December 21, 2026 (merged from Drive `AGENTS.md` + PR #73 verified state)  
> **CI Baseline (`feat/osint-plugin-suite`):** 581+ regression tests passing across `regression`, `test`, `lint`, `typecheck`, `docker`, `preflight`, `readiness`, `contract`, and `status`.

---

## Hardware & Runtime Context

- **Primary Local Hosts:** CPU-only Linux machines (`kevin` / OmniSlim mini tower, no dedicated GPU required).
- **Constraint:** Do not introduce mandatory GPU/CUDA dependencies; all local persistence, FTS5 indexing, gateway auth, and offline tests must run cleanly on CPU-only hardware.
- **Local LLM Backend:** Ollama (`qwen2.5:1.5b` or `qwen3:4b`; expect high multi-core CPU load during inference). Set `NO_PROXY=127.0.0.1,localhost` when running local Ollama.
- **Cloud Fallback Chain:** `disk cache → LRU → Groq → Kimi → HF Pro → Gemini → local Ollama` (`core/generation.py`, `RateGovernor max_concurrency = 20`).

---

## Environment Setup

```bash
# Python 3.12+ virtual environment
python3.12 -m venv .venv
source .venv/bin/activate

# Install Python dependencies & editable package
pip install -r requirements.txt
pip install -e .

# System dependency (required for sounddevice / core/plugins/voice.py)
sudo apt-get update && sudo apt-get install -y libportaudio2 portaudio19-dev

# Dev & verification tools
pip install ruff pytest pytest-asyncio mypy bandit

# Environment configuration
cp .env.example .env
# Set DRIFT_VAULT_SECRET in production (SvalbardVault fails closed if default secret is used in DRIFT_ENV=production)
```

---

## Verified Verification & Test Commands

Run these before committing or opening/updating a PR:

```bash
# 1. Full pytest suite
python3 -m pytest -q tests/

# 2. Recursive Cognitive Matrix & SIGKILL Restart Harness (isolated temp dir)
python3 -m unittest -v tests/test_cognitive_matrix_harness.py
python3 -m harness.run_matrix --fixture fixtures/stale_rule.json --arms drift,sqlite_baseline

# 3. Scope-Gated OSINT End-to-End Demo & Subprocess Restart Proof
PYTHONPATH=. python3 scripts/demo_osint.py

# 4. ANCHOR 11-Topic Knowledge Corpus Index & Recall Smoke
python3 scripts/ingest_knowledge.py

# 5. Concurrent Gateway & Auth TTL Cache Load Test (45 concurrent reqs, 0 lock errors)
python3 scripts/load_test_concurrent.py

# 6. Lint & format check on touched files (must be 0 errors)
ruff format --check <changed_files>
ruff check <changed_files>
```

---

## Live API Verification

```bash
# Start FastAPI server (port 8765)
python3 interfaces/api.py

# Health check
curl -s http://127.0.0.1:8765/api/health

# Live telemetry & Homeostasis sync
curl -s http://127.0.0.1:8765/api/observer
curl -s http://127.0.0.1:8765/api/phi

# Memory Doctor diagnostics
curl -s http://127.0.0.1:8765/api/memory-doctor

# Condition-isolated RCCE turn (C0_stateless | C1_ablated | T_full_rcce)
curl -s -X POST http://127.0.0.1:8765/api/rcce/turn \
  -H "Content-Type: application/json" \
  -d '{"prompt":"Return active policy","condition":"C0_stateless","tx_id":"smoke-1","persist":false}'
```

---

## Core Repository Map

```
infj-bot/
├── core/
│   ├── being.py                  # CognitiveState + AgencyState + snapshot_cognitive_state() -> being.db
│   ├── homeostasis.py            # 7 live needs + sync_true_metrics() -> homeostasis.db
│   ├── global_workspace.py       # Tiered GWT + _lantern_4_veto() + Svalbard/PEDI integration
│   ├── svalbard_vault.py         # SHA-256 hash-chained + HMAC-SHA256 sealed episodic ledger
│   ├── pedi_metrics.py           # 3D Fly-by-wire Identity-Regulator PEDI (AnchorResult)
│   ├── phi_proxy.py              # IIT-inspired 7D qualia proxy (renamed from iit_consciousness.py)
│   ├── emotional_field.py        # Fe relational-affective state machine (RESONANCE_MAP)
│   ├── intuition.py              # Ni implicit pattern accumulation & hunch validation
│   ├── shadow.py                 # Archetypes, projection checks, integration stages
│   ├── embodiment.py             # Heartbeat, breath, posture, temperature, tension map
│   ├── unified_memory.py         # SQLite-first spine + Chroma mirror (recall_sync & recall_raw_sync)
│   ├── rcce_routing.py           # Condition-isolated generation & supersession filtering
│   ├── cognitive_architecture.py # Restart-safe plugin registry (has_custom_factory / bind_factory)
│   ├── gateway.py                # HardenedGatewayMiddleware (cap=15, WAL + 60s TTL auth cache)
│   ├── generation.py             # RateGovernor (max_concurrency=20, normalized cache keys)
│   ├── mcp_server.py             # 17 live Drift MCP tools
│   └── plugins/                  # anchor_knowledge, osint, osint_playbooks, dreamer, voice, etc.
├── metrics/
│   └── pedi.py                   # 7D State-Fluidity PEDI across context-window resets
├── ANCHOR/
│   ├── knowledge_provider.py     # Offline structured knowledge search/ref provider
│   └── knowledge/                # 11 curated Markdown domains + manifest.json
├── harness/                      # Isolated SIGKILL restart & recursive cognitive matrix harness
├── benchmarks/                   # Condition-isolated RCCE lab harness & worker
├── interfaces/                   # FastAPI (api.py), CLI (main.py), Memory Doctor UI
├── scripts/                      # ingest_knowledge.py, load_test_concurrent.py, demo_osint.py
└── docs/                         # ARCHITECTURE.md, drift_cognitive_architecture_paper_v1.1.md, legacy/drift-wiki/
```

---

## Non-Negotiable Architectural & Safety Invariants

1. **Defensive-Only Cyber Boundary (`core/brain.py` & `core/plugins/osint.py`):** No stealth, evasion, malware, or exploit guidance. Passive OSINT runs strictly behind fail-closed `ScopeGate` authorization.
2. **Non-Manipulation & Peer Dignity (`ANCHOR/knowledge/drift_genesis_and_principles.md`):** Emotional modeling and behavioral analytics must never be used to covertly manipulate users or bypass consent.
3. **Production Store Isolation (`harness/store.py`):** Automated test harnesses must refuse `~/.drift_os`, `<repo>/data`, `DRIFT_OS_ROOT`, `ANCHOR_DATA_ROOT`, and `ANCHOR_VAULT_ROOT`.
4. **Svalbard Sealing Guard:** Only `STABLE` or `EVOLVING` PEDI cycles may seal core memories; `HOLD_*` and `CORRECTING` cycles suppress deposits.
5. **Honest Evidence Labeling (ANCHOR):** Never fabricate metrics or report skipped/blocked checks as passing. Use strict status labels (`verified`, `failed`, `blocked`, `not_run`).
6. **Zero `*.bak*` Debris:** Never commit backup files (`*.bak*`, `*_backup.py`).
7. **Naming Note:** DRIFT refers to Julien James (`timeless-hayoka`) internally as `Jude` or `crex` in companion contexts — this is intentional. Do not commit personal family names or private credentials into public docs or knowledge files.
