---
layout: default
---

# Verification, Benchmarks & Published Research

> *"A diagnostic platform should not merely assign an AI system a score. It should produce the reproducible evidence required to understand and repair the underlying defect."*

Every architectural claim in **PHI // DRIFT** is governed by **ANCHOR** evidence discipline: nothing counts as passing unless an automated check runs against isolated fixtures and preserves its raw artifacts under one of four strict verdicts — `verified`, `failed`, `blocked`, or `not_run`.

---

## 1. Published Zenodo Research Records

### PHI // DRIFT Vol. 1 — Sensor Validity & PEDI / Svalbard (`10.5281/zenodo.20350249`)
- **Revised Manuscript (`v1.1`):** [`docs/drift_cognitive_architecture_paper_v1.1.md`](../../drift_cognitive_architecture_paper_v1.1.md)
- **Core Empirical Finding:** Across `110` live cycles (`homeostasis.db`, mean coherence `0.866`, std `0.032`, slope `-0.015/hr`, ~23s loop period) and `35` window-transition snapshots (`pedi.db`), `31%` of transition readings reported phantom crisis values (`< 0.05`) or the degenerate-anchor `0.16667` signature (`1 - 1.25 / 1.5`).
- **Architectural Fix:** Decoupled measurement from sensor validity via `AnchorResult(anchor, valid, reason)` in `core/pedi_metrics.py`, anchored to SHA-256 hash-chained / HMAC-signed `SvalbardVault` blocks (`core/svalbard_vault.py`), and protected vault sealing behind `GlobalWorkspace._lantern_4_veto()` (`STABLE` and `EVOLVING` cycles only).

### PHI // DRIFT II (Vol. 2) — KEVIN-RCCE-001 v5 (`timeless-hayoka/rcce@a0d768b`)
- **Setup:** 4-arm, 25-probe evaluation harness (`100` observations per run) testing subprocess-restart continuity locally with zero mocks and SHA-256 artifact sealing (`evidence/*.sha256`).
- **Arms:** Arm A (`qwen2.5:1.5b` stateless), Arm B (`qwen-kevin:1.5b` stateless), Arm C (minimal flat-file persistence), Arm D (full PHI // DRIFT SQLite + ChromaDB).
- **Verified Results:**
  - **100% Deterministic Replication:** Two independent sealed 100-trial runs (`run_20261218T045423233223Z_bdace1ce` and `run_20261218T051914352268Z_4e5a901b`) produced identical per-probe verdicts (`SHA256SUMS` verified `OK`).
  - **1.5B Scale Finding:** Under strict fence-free scoring at 1.5B parameters, Arm C scored `56.0%` (`14/25`) vs. Arm D `36.0%` (`9/25`). A follow-up `qwen3:4b` restart canary (`CONT-01..05`) achieved `5/5` subprocess-restart retrieval on both arms (with `9/10` strict failures caused by Markdown JSON fences), isolating the gap to 1.5B system-prompt overhead rather than persistence loss.

---

## 2. Recursive Cognitive Matrix & `SIGKILL` Restart Harness (`harness/`)

To prove memory continuity survives hard OS termination rather than in-memory caches, `harness/` runs matched arms (`drift` vs. `sqlite_baseline`) across isolated temp directories (refusing `~/.drift_os`, `<repo>/data`, `DRIFT_OS_ROOT`, `ANCHOR_DATA_ROOT`, and `ANCHOR_VAULT_ROOT`):

1. **Suite A — Seed-and-Kill Restart:** Lifetime 1 seeds stale rule `v1`, writes superseding correction `v2`, corrupts the vector mirror with a ghost `v1` entry, and is killed via `SIGKILL` (`exit_code = -9`). Lifetime 2 cold-boots a new OS process (distinct PID), reconciles the vector mirror strictly from SQLite, and dumps the verbatim boot prompt + SHA-256 + unified diff.
2. **Suite B — Two-Lifetime Scripted Replay:** Replays multi-write supersession across two process lifetimes.
3. **Suite C — Adversarial & Graceful Degradation:** Tests stale injection, unresolved same-version contradiction uncertainty, missing-evidence non-bluffing, and hard recursion-cap halting.

**Verified Cross-Arm Score (`fixtures/stale_rule.json`):**
- `drift`: **`8/8` verified**, `0` failed, `0` blocked
- `sqlite_baseline`: **`0/8` verified**, `8` failed (honestly exposing stale leakage and silent last-write-wins behavior)

```bash
python3 -m harness.run_matrix \
  --fixture fixtures/stale_rule.json \
  --arms drift,sqlite_baseline
```

---

## 3. RCCE Condition-Isolated Lab Harness (`benchmarks/rcce_lab_harness.py`)

Evaluates Hypotheses **H1–H5** across three strict conditions:
- **`C0_stateless`:** Zero memory read/write, zero homeostasis, isolated generation (`core/rcce_routing.py:generate_rcce_isolated`).
- **`C1_ablated`:** Unweighted raw similarity retrieval (`core/unified_memory.py:recall_raw_sync`), no supersession filtering, no DMU/homeostasis.
- **`T_full_rcce`:** DMU-weighted recall (`recall_sync`), supersession filtering (`filter_and_rank_for_rcce`), and live homeostasis summary.

**Hardening Guarantees:**
- Concurrent `tx_id` idempotency in `/api/rcce/turn` with uncommitted-leader follower retry/re-election (`interfaces/api.py`).
- HTTP transport timeouts, `OSError`, `http.client.HTTPException`, and `JSONDecodeError` converted cleanly into single-trial `RuntimeError` so runs still seal `summary.json` and `SHA256SUMS`.

---

## 4. Memory Doctor & AI Memory Weakness Catalog (AMWC `M001–M015`)

**Memory Doctor** (`interfaces/memory_doctor_web.py`, mounted at `/memory-doctor`) provides automated local SQLite/Chroma diagnostics, Google Drive memory audits, repo test/fix automation (`pytest`, `ruff`), and The Forge self-validation loop. Its standardized defect taxonomy (**AMWC**) defines 15 reproducible weakness classes:

| ID | Memory Defect | ID | Memory Defect |
|----|---------------|----|---------------|
| `M001` | Stale memory influence | `M009` | Deleted memory resurrection |
| `M002` | Contradictory memory | `M010` | Memory corruption |
| `M003` | Duplicate memory | `M011` | Correction retention failure |
| `M004` | Memory persistence failure | `M012` | Strategy state contamination |
| `M005` | Context truncation | `M013` | Memory compaction information loss |
| `M006` | Retrieval omission | `M014` | Provenance failure |
| `M007` | Identity contamination | `M015` | Unauthorized memory access |
| `M008` | Unverified inference reinforcement | | |

---

## 5. Production Concurrency & CI Verification (`infj-bot` PR #73)

- **Load Verification (`scripts/load_test_concurrent.py`):** Verified `45/45` concurrent HTTP `200`, peak in-flight `15/15`, `0` SQLite `database is locked` errors, TTL auth cache hits (`42` cache vs. `4` DB hits), p95 `90.02 ms`, throughput `401.08 req/s`.
- **GitHub Actions CI (`12ea73f`):** `regression`, `test`, `lint`, `typecheck`, `docker`, `preflight`, `readiness`, `contract`, and `status` all **PASS**.
