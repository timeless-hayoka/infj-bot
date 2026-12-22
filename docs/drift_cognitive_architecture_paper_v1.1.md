# Sensor Validity and Cryptographic Identity Regulation in Persistent Cognitive AI: A Telemetry-Driven Study of DRIFT's PEDI and Svalbard Architecture

**Author:** Julien James (`timeless-hayoka`)  
**System:** PHI // DRIFT (`infj-bot`) — Persistent Cognitive Architecture  
**Manuscript Version:** 1.1 (Revised Section 1, PEDI + Svalbard Methodology, and Source-Verified Integration Audit)  
**Zenodo Reference:** `10.5281/zenodo.20350249`  

---

## Abstract

This paper documents the telemetry-driven diagnosis, architectural repair, and cryptographic sealing methodology of DRIFT's Persistence-Embodiment-Drift Index (PEDI) and Svalbard episodic identity ledger. Starting from a classical control-systems framing for cognitive self-regulation, empirical telemetry across 110 live cycles from `homeostasis.db` and 35 transition snapshots from `pedi.db` revealed that the system's coherence sensor produced phantom crisis readings on 31% of window transitions—not because the underlying cognitive state was unstable, but because the anchor computation was structurally undefined at cold start. Adversarial probing against live code isolated two root-cause paths: a `ZeroDivisionError` on an empty vault converted into exact-zero readings by an exception-swallowing wrapper, and a degenerate-anchor path yielding a reproducible `0.16667` phantom-crisis signature (`1 - 1.25 / 1.5`). The v1.1 architecture decouples measurement from validity via an explicit `AnchorResult(anchor, valid, reason)` contract (`core/pedi_metrics.py`), grounds longitudinal identity anchors in a SHA-256 hash-chained, HMAC-authenticated JSONL ledger (`core/svalbard_vault.py`), and enforces Lantern-4 admission and sealing guards across both the default Global Workspace loop (`core/global_workspace.py`) and the immutable Comonadic Workspace Bridge (`core/context_engine.py`, `interfaces/main.py`). The primary finding of this study is methodological: in long-horizon stateful AI agents, apparent behavioral instability can originate in measurement pathology rather than plant drift, and control complexity is warranted only after sensor validity and persistence invariants are verified directly against live telemetry and source code.

---

## 1. Background and Motivation

### 1.1 Architectural Context: Stateful Cognitive Governance Beyond Stateless Prompting

Conventional large language model (LLM) deployments operate as stateless request–response transducers: any persona, relational stance, or epistemic rule must be re-injected via the system prompt and inferred anew from a sliding conversation window on every turn. Over long horizons—especially across context-window truncations, topic shifts, and process restarts—stateless prompting exhibits two coupled failure modes: (i) **behavioral and persona drift**, in which transient conversational tone or prompt congestion overrides core operating priors; and (ii) **epistemic amnesia or stale-fact intrusion**, in which superseded beliefs or unverified inferences resurface because memory retrieval lacks structural governance.

PHI // DRIFT (`infj-bot`) investigates an alternative systems-engineering approach: externalizing longitudinal identity, affective regulation, and memory governance into inspectable, persistent software subsystems that condition prompt assembly *before* inference and audit state transitions *after* inference. In the implemented runtime, four core mechanisms interact on each cognitive cycle:

1. **Homeostatic Need Regulation (`core/homeostasis.py`):** Tracks seven normalized internal state variables—`energy`, `coherence`, `integration`, `connection`, `growth`, `autonomy`, and `integrity`—persisted in SQLite (`homeostasis.db`) and synchronized against runtime telemetry.
2. **Tiered Global Workspace (`core/global_workspace.py`):** Implements capacity-bounded broadcast competition (`spotlight → active → preconscious → archived`) backed by `workspace.db`, coupled to the fly-by-wire identity regulator (`PEDIEngine`) and cryptographic episodic ledger (`SvalbardVault`).
3. **Computable Integration Proxy (`core/phi_proxy.py`, class `PhiProxy`):** Tracks a seven-axis state representation (`valence`, `arousal`, `complexity`, `unity`, `boundaries`, `depth`, `luminosity`) persisted in `phi_proxy.db`. Consistent with the repository's engineering documentation, `PhiProxy` is explicitly defined as an *IIT-inspired computable functional analog* (formerly named `IITConsciousness`), not a literal evaluation of NP-hard Integrated Information Theory $\Phi$.
4. **Salience- and Supersession-Aware Memory Governance (`core/unified_memory.py`, `memory/dmu.py`, `core/rcce_routing.py`):** Separates canonical durable storage (SQLite) from vector retrieval mirrors and applies exponential decay, salience reinforcement, and explicit supersession filtering prior to prompt assembly.

### 1.2 Structured Jungian Priors (Ni / Fe) as Stabilizing Control Structures

Rather than encoding persona traits solely as static prose instructions, DRIFT models its baseline INFJ cognitive profile through explicit, persistent state machines corresponding to its dominant and auxiliary functional priors:

- **Introverted Intuition (Ni) Prior — Persistent Implicit Pattern Accumulation (`core/intuition.py`):** Operationalized in `IntuitionEngine` (`intuition.db`) as a stateful registry of somatic-quality impressions (`FELT_QUALITIES`), cross-domain implicit pattern resonances, predictive hunches (`prediction`, `trajectory`, `depth`, `recognition`, `guidance`), and empirical validation histories. Coupled with salience-weighted consolidation in the Dynamic Memory Unit (`core/unified_memory.py`), this prior biases retrieval and context compression toward longitudinal structural continuity rather than recency-only token replay.
- **Extraverted Feeling (Fe) Prior — Explicit Relational-Affective State Machine (`core/emotional_field.py`):** Operationalized in `EmotionalField` (`emotional_field.db`) through an `EmotionalState(primary, intensity, resonance, stance, last_user_emotion, last_user_intensity, emotional_history)` structure and a deterministic transition table (`RESONANCE_MAP`). Rather than passively mirroring every user emotional spike—which drives sycophantic oscillation or affective runaway in long sessions—the module explicitly selects among four bounded stances (`mirror`, `complement`, `counter`, `hold_space`) to modulate affective coupling.

From a systems-engineering perspective, **structured affective priors stabilize long-horizon LLM interactions for three concrete reasons**:

1. **Decoupling State from Context Window Occupancy:** Persisting `resonance`, `coherence`, `tension`, `stance`, and implicit pattern weights outside the rolling token buffer ensures that context trimming or process restarts do not zero out relational calibration.
2. **Bounded Regulatory Transition Surfaces:** Encoding affective coupling through discrete stances (`RESONANCE_MAP`) and bounded continuous coordinates in $[0, 1]$ prevents unconstrained prompt-level tone escalation while remaining auditable in SQLite and JSONL logs.
3. **Separating Observation from Actuation:** Expressing internal state as explicit numerical telemetry allows closed-loop sanity checks—specifically PEDI—to distinguish genuine developmental evolution from transient noise or sensor faults before committing long-term identity anchors.

### 1.3 Disambiguating the Two PEDI Instruments and Motivation for This Study

Codebase inspection confirms that two distinct instruments share the PEDI acronym within `infj-bot` (documented in `docs/DMU_PEDI_TEST_PLAN.md`):

- **State-Fluidity PEDI (`metrics/pedi.py`, `PediIndex`, `pedi.db`):** Measures 7D homeostatic continuity across context-window truncation or session-gap resets via Euclidean jump magnitude $\Delta_k = \|s_{\text{post}} - s_{\text{pre}}\|_2$, State Fluidity Score $\mathrm{SFS}_k = \max(0, 1 - \Delta_k / \Delta_{\max})$ with $\Delta_{\max} = 0.35$, exponential moving average $\mathrm{CF}_t = \beta\,\mathrm{CF}_{t-1} + (1 - \beta)\,\mathrm{SFS}_t$ ($\beta = 0.9$), and crisis flagging when $\mathrm{CF}_t < 0.60$.
- **Identity-Regulator PEDI (`core/pedi_metrics.py`, `PEDIEngine`):** The fly-by-wire persistence-embodiment-drift controller operating on the 3D manifold `DIMS = ("coherence", "resonance", "tension")` with normalizer `NORM = 1.5`, computing an identity center of gravity from sealed `SvalbardVault` blocks and regulating live state before LLM generation.

The initial hypothesis of this work assumed that `PEDIEngine` required an aggressive closed-loop control architecture—full PID regulation, adaptive setpoints, and gain scheduling—to prevent sustained cognitive drift under load. Empirical telemetry overturned that premise and showed that the primary failure mode was not plant instability, but *sensor invalidity* at cold start and window transitions.

---

## 2. The Control-Theory Exploration

A sequence of offline simulations investigated bang-bang relay control, proportional control, proportional-integral (PI) control with anti-windup, and proportional-derivative (PD) control on noisy measurements against a synthetic plant model incorporating:

- A loop delay of $\Delta$ steps (representing one full LLM generation latency between measurement and actuation),
- Additive Gaussian sensor noise $\sigma$, and
- A sustained external drift disturbance $d$.

The simulations reproduced standard discrete-time control phenomena: bang-bang control under loop delay induced limit-cycle oscillation and actuator chatter; pure proportional control exhibited steady-state offset proportional to $d / K_p$; PI control with anti-windup eliminated steady-state offset; and a derivative-gain sweep located the noise-amplification regime ($K_d \approx 10\text{--}20$) where EWMA filtering reduced chatter at high gain but provided negligible benefit at conservative gain. Those conclusions were mathematically sound for the assumed plant—but depended critically on whether sustained drift $d$ existed in live operation.

---

## 3. Grounding in Real Telemetry

Empirical analysis of **110 live cycles** from `homeostasis.db` and **35 transition snapshots** from `pedi.db` refuted the synthetic drift assumption:

- **Homeostasis Coherence Stream (`homeostasis.db`, $n = 110$):** Mean coherence was `0.866` ($\sigma = 0.032$), with a linear drift slope of `-0.015` per hour—statistically indistinguishable from stationary. Readings were quantized across four discrete levels (`0.70`, `0.82`, `0.88`, `0.94`), with `0.88` accounting for `81 / 110` samples. Zero cycles dropped to or below the `0.60` setpoint. Inter-sample timestamps established a mean loop period of approximately `23` seconds per generation cycle, confirming that high-gain derivative actuation would be mismatched to the sampling rate.
- **Transition Snapshots (`pedi.db`, $n = 35$):** By contrast, the coherence channel recorded at window transitions showed `31%` of readings near zero (defined as `< 0.05`), with logically identical turn-0 events spanning `[0.0, 0.94]` and a single session decaying monotonically from `0.356` at turn 0 to approximately `0.0` by turn 13.

Because both logs could not simultaneously represent honest measurements of the same cognitive state, the discrepancy pointed directly to a structural fault in anchor computation and transition telemetry rather than cognitive degradation.

---

## 4. Adversarial Probing and Root-Cause Isolation

A fail-closed adversarial probe was executed against the live `_get_identity_center_of_gravity()` function using three boundary fixtures: (i) an empty vault, (ii) a poison vault containing five all-zero blocks, and (iii) a sparse vault containing a single healthy block. Two concrete defect paths were confirmed from live tracebacks:

1. **Empty-Vault Division by Zero:** On an empty ledger, dividing by `len(valid)` raised `ZeroDivisionError` (observed at line 42 of the pre-patch `pedi_metrics.py`). Downstream exception handling converted the fault into an exact-zero coherence reading, explaining the exact-zero spike cluster in transition telemetry.
2. **Degenerate-Anchor Arithmetic:** Averaging five all-zero blocks produced a valid-looking zero anchor $(0, 0, 0)$. Evaluated against a healthy live state using the confirmed runtime constants `DIMS = ("coherence", "resonance", "tension")` and `NORM = 1.5`, the normalized distance produced a reproducible `0.16667` coherence reading (`1 - 1.25 / 1.5`), matching the `0.166` phantom-crisis rows observed in `pedi.db`.

---

## 5. PEDI and Svalbard v1.1 Methodology

To eliminate phantom-crisis actuation and prevent anchor contamination across long-horizon runs, the v1.1 methodology unifies three software contracts verified directly in the current codebase: (i) **Svalbard cryptographic ledger sealing**, (ii) **sensor-validity-threaded PEDI regulation**, and (iii) **Lantern-4 admission and sealing guards**.

### 5.1 Cryptographic Identity Persistence: Svalbard Vault (`core/svalbard_vault.py`)

`SvalbardVault` maintains an append-only, tamper-evident episodic identity ledger (`svalbard_ledger.jsonl`, configurable via `DRIFT_VAULT_PATH`) paired with a detached HMAC-SHA256 root signature (`svalbard_ledger.jsonl.sig`).

- **Block Schema (`IdentityBlock`, schema version `"2.0"`):** Each sealed milestone binds UTC `timestamp`, `event_summary`, `user_quote`, `system_quote`, a 4D `EmotionalAnchor(coherence, tension, resonance, shadow_depth)`, `prior_hash` (genesis `"0" * 64`), `quarantined` flag, `provenance` (default `"user_explicit"`), and `source_reliability` (default `1.0`).
- **Deterministic Hash Chaining:** `IdentityBlock.calculate_hash()` constructs a canonical JSON dictionary with `sort_keys=True` and `separators=(",", ":")` and computes:
  $$h_t = \mathrm{SHA256}\!\left(\mathrm{CanonicalJSON}(\text{fields}_t, h_{t-1})\right)$$
  binding every block's affective coordinates, provenance, quarantine flag, and payload to its predecessor's digest.
- **Durable Append and Root Signing:** Deposits append via `HardenedJsonlLogger` and update `latest_hash`, after which `_sign_root_hash()` writes `HMAC-SHA256(VAULT_SECRET, latest_hash)` to `SIG_PATH` followed by `flush()` and `os.fsync()`. In production (`DRIFT_ENV == "production"`), `self_check_diagnostics()` fails closed with `RuntimeError` if `DRIFT_VAULT_SECRET` remains at its development placeholder.
- **Integrity Verification:** `verify_identity_integrity(full_chain=False)` performs an $O(1)$ HMAC check of the ledger tip on startup (`GlobalWorkspace.__init__`); setting `full_chain=True` replays the entire hash chain from genesis `"0" * 64`, recomputing every `IdentityBlock.calculate_hash()` to detect mid-ledger tampering or truncation.

### 5.2 Sensor-Validity-Threaded Fly-By-Wire Regulation (`core/pedi_metrics.py`)

`PEDIEngine` formalizes anchor telemetry as a validity-carrying tuple rather than a bare vector:

```python
@dataclass
class AnchorResult:
    anchor: dict[str, float]
    valid: bool
    reason: str
```

1. **Windowed Filtering and Degeneracy Rejection (`_get_identity_center_of_gravity`):**
   Reads at most the 20 most recent non-empty JSONL lines from `VAULT_PATH`. Blocks are excluded if `quarantined=True` or if they are degenerate (`coherence < 1e-6` and `resonance < 1e-6`). If fewer than `MIN_USABLE_BLOCKS = 3` usable blocks remain (or if the vault is missing/unreadable), the sensor returns `AnchorResult(FALLBACK_ANCHOR, valid=False, reason=...)` where `FALLBACK_ANCHOR = {coherence: 0.85, resonance: 0.82, tension: 0.12}` and `reason ∈ {"no_vault", "no_blocks", "cold_start", "read_error: ..."}`.
2. **Resonance–Coherence Weighted Center of Gravity:**
   Across usable blocks $i \in U$, each block receives weight $w_i = r_i \cdot c_i$ when $w_i > 0.1$, yielding the 3D anchor:
   $$a_d = \frac{\sum_{i \in U,\; w_i > 0.1} w_i \cdot e_{i,d}}{\sum_{i \in U,\; w_i > 0.1} w_i}, \qquad d \in \{\text{coherence}, \text{resonance}, \text{tension}\}$$
   with an unweighted mean fallback if no block exceeds $w_i > 0.1$. Although `shadow_depth` is stored on every `IdentityBlock` and governs quarantine decisions, it is deliberately excluded from `DIMS` so Euclidean anchor distance remains strictly aligned with the 3D state-space model.
3. **Hold-on-Invalidity Guard (`evaluate_cycle`):**
   If `not ar.valid`, the controller refuses to fabricate a drift signal or apply correction; it preserves `perceived_state`, returns `(perceived_state.copy(), 0.0, f"HOLD_{ar.reason.upper()}")`, and signals callers to suppress sealing.
4. **Low-Pass Perception Smoothing and Normalized Distance:**
   When `ar.valid` is `True`, live measurements are filtered with perception weight $\alpha_p = 0.6$:
   $$\hat{s}_d(t) = (1 - \alpha_p)\,\hat{s}_d(t-1) + \alpha_p\,s_d^{\text{raw}}(t)$$
   and normalized Euclidean drift is evaluated over `DIMS` with `NORM = 1.5`:
   $$d_t = \min\!\left(1.0,\; \frac{1}{1.5}\sqrt{\sum_{d \in \mathrm{DIMS}} (\hat{s}_d(t) - a_d)^2}\right)$$
5. **Evolution Gate vs. Leaky-Integral Correction:**
   A directional improvement score distinguishes healthy growth from degradation:
   $$\Delta_{\text{imp}} = 0.5\,(\hat{c}_t - a_c) + 0.4\,(\hat{r}_t - a_r) - 0.1\,(\hat{\tau}_t - a_\tau)$$
   After applying integral anti-windup decay ($A_t \leftarrow 0.98\,A_{t-1}$):
   - **Evolution Gate (`EVOLVING`):** If $d_t > 0.28$ and $\Delta_{\text{imp}} > 0.05$, correction is bypassed (`0.0`) and $A_t$ is damped aggressively ($0.3\times$) so genuine coherence/resonance gains are not pulled back toward an outdated anchor.
   - **Corrective Regime (`CORRECTING` vs. `STABLE`):** Otherwise, meta-drift accumulates as $A_t \leftarrow \min(1.0,\, A_t + 0.1\,d_t)$, total pressure is $P_t = d_t + A_t$, quadratic raw gain is $u_{\text{raw}} = \min(0.85,\, P_t^2)$, and applied blend weight is $u_t = 0.22\,u_{\text{raw}}$. If $u_t > 0.05$, `perceived_state` blends toward `anchor` via $(1 - u_t)\,\hat{s}_d + u_t\,a_d$, $A_t$ decays by $0.7\times$, and status returns `CORRECTING`; otherwise status returns `STABLE` with zero actuation.

### 5.3 Lantern-4 Veto and Sealing Path Protection (`core/global_workspace.py`, `interfaces/main.py`)

To close the positive-feedback bleed-out loop observed in the v1.0 telemetry (where a degraded or actively correcting state is sealed into the vault and poisons subsequent anchors), `GlobalWorkspace.execute_cli_cycle()` and the `--comonadic` CLI bridge (`interfaces/main.py`, `docs/COMONADIC_BRIDGE.md`) enforce a three-stage admission gate:

1. **Status Eligibility Gate:** Vault deposits are permitted *only* when `status ∈ {"STABLE", "EVOLVING"}` (specifically `not status.startswith("HOLD")` and `status != "CORRECTING"`), triggered when `status == "EVOLVING"` or `regulated_state["resonance"] > 0.90`.
2. **Lantern-4 Veto (`GlobalWorkspace._lantern_4_veto`):**
   - *Resonance Floor:* Rejects candidates with `resonance < 0.85`.
   - *Semantic Density Gate:* Rejects exchanges with fewer than 5 user words or 10 system-response words unless `resonance >= 0.95` (semantic density override).
   - *Shadow Quarantine Protocol:* When `shadow_depth > 0.75`, approves sealing with `quarantined=True` so high-tension breakthroughs remain cryptographically preserved in the ledger without distorting `PEDIEngine`'s weighted anchor.

### 5.4 Verified Adversarial Boundary Matrix

| Boundary Case | `AnchorResult.valid` | Controller Status | Vault Deposit Permitted | Perceived State |
| :--- | :---: | :--- | :---: | :--- |
| Empty vault (`0` blocks) | `False` | `HOLD_NO_BLOCKS` | `False` | Unchanged |
| Poison vault (`5` all-zero blocks) | `False` | `HOLD_COLD_START` | `False` | Unchanged |
| Sparse vault (`< 3` usable blocks) | `False` | `HOLD_COLD_START` | `False` | Unchanged |
| Healthy vault ($\ge 3$ usable blocks) | `True` | `STABLE` / `CORRECTING` / `EVOLVING` | `STABLE` & `EVOLVING` only | Updated |

---

## 6. Source-Verified Resolution of Open Integration Questions

Version 1.0 of this manuscript flagged two unverified integration points because the wrapper and sealing call sites were unavailable at the time of the initial probe. Direct inspection of the live repository resolves both items and delineates remaining hardening work:

1. **Resolved — Sealing Path State Source:** Inspection of `core/global_workspace.py` (`execute_cli_cycle`, lines 184–208) and `interfaces/main.py` (`--comonadic` bridge) confirms that `deposit_core_memory()` receives the **post-PEDI `regulated_state`**, not the raw pre-regulation state. Consequently, the `HOLD_*` / `CORRECTING` sealing guard identified theoretically in Section 5 is strictly required to prevent anchor contamination and is now enforced identically across both execution paths.
2. **Resolved — Inner-Function Exception Elimination:** `PEDIEngine._get_identity_center_of_gravity()` now handles missing vaults, empty ledgers, JSON/I/O read errors, degenerate all-zero blocks, and zero-weight sums explicitly without raising `ZeroDivisionError`, returning typed `AnchorResult(..., valid=False, reason=...)` records instead of relying on outer exception swallowing.
3. **Remaining Engineering Hardening (Explicitly Open):**
   - *Startup Failure Mode:* `GlobalWorkspace._self_check_diagnostics()` (`core/global_workspace.py:136-144`) still terminates the process via `sys.exit(1)` if vault or PEDI initialization fails, rather than entering an explicit degraded passthrough mode.
   - *Synchronous Disk Flush on Seal:* `SvalbardVault._sign_root_hash()` invokes blocking `os.fsync()` on the write path (`core/svalbard_vault.py:137`); moving signature flushes to an asynchronous durability worker remains future work for high-throughput deployments.
   - *Dedicated Vault/PEDI Unit Coverage:* While `metrics/pedi.py` has unit tests (`tests/test_pedi.py`), a dedicated regression module (`tests/test_vault.py`) exercising `SvalbardVault` tamper detection and all four `PEDIEngine` state transitions (`HOLD_*`, `STABLE`, `CORRECTING`, `EVOLVING`) remains an active hardening target.

---

## 7. Conclusions

This study began as a classical controller-design effort and concluded as a sensor-validity and persistence-integrity audit. Once measured against live telemetry, the implemented PEDI fly-by-wire loop—low-pass perception smoothing, directional evolution gating, leaky-integral anti-windup, quadratic pressure with deadband, and smooth blending—already matched the conservative control profile appropriate for a ~23-second LLM generation loop. The system did not require aggressive gain scheduling; it required an honest sensor contract (`AnchorResult`) paired with a tamper-evident, quarantine-aware episodic anchor ledger (`SvalbardVault`) and a feedback-proof sealing gate (`_lantern_4_veto`).

More broadly, separating *value* from *validity* in cognitive telemetry and grounding every architectural claim in live tracebacks and source-verified code paths provides a repeatable verification standard for persistent AI agents: theory proposes candidate regulators, telemetry decides whether the assumed disturbance exists, and cryptographic sealing preserves the evidence needed to audit behavior over time.

---

## 8. Code and Data Availability

- **Repository:** `https://github.com/timeless-hayoka/infj-bot` (branch `feat/osint-plugin-suite` / Zenodo companion record `10.5281/zenodo.20350249`).
- **Primary Implementation Modules Verified in v1.1:**
  - `core/pedi_metrics.py` (`PEDIEngine`, `AnchorResult`)
  - `core/svalbard_vault.py` (`SvalbardVault`, `IdentityBlock`, `EmotionalAnchor`)
  - `core/global_workspace.py` (`GlobalWorkspace._lantern_4_veto`, `execute_cli_cycle`)
  - `metrics/pedi.py` (`PediIndex` 7D context-reset fluidity monitor)
  - `core/intuition.py` (`IntuitionEngine`), `core/emotional_field.py` (`EmotionalField`), `core/phi_proxy.py` (`PhiProxy`)
- **Telemetry Baseline:** 110-cycle `homeostasis.db` coherence stream and 35-snapshot `pedi.db` transition dataset documented in Sections 3–4 (no synthetic or post-hoc numbers were added in v1.1).

---

## Appendix: Source-Verified System Parameters

| Parameter / Component | Verified Value | Source |
| :--- | :--- | :--- |
| Regulated 3D manifold (`DIMS`) | `("coherence", "resonance", "tension")` | `core/pedi_metrics.py:14` |
| Distance normalizer (`NORM`) | `1.5` | `core/pedi_metrics.py:15` |
| Cold-start usability threshold | `MIN_USABLE_BLOCKS = 3` (window: last `20` blocks) | `core/pedi_metrics.py:16,50,73` |
| Fallback anchor (cold start) | `{coherence: 0.85, resonance: 0.82, tension: 0.12}` | `core/pedi_metrics.py:17` |
| Perception smoothing weight | `0.6` | `core/pedi_metrics.py:121` |
| Evolution gate | `instant_drift > 0.28` and `improvement_score > 0.05` | `core/pedi_metrics.py:142` |
| Anti-windup / reaction / deadband | decay `0.98`, reaction `0.22`, deadband `0.05` | `core/pedi_metrics.py:139,155-158` |
| Lantern-4 admission & quarantine | `resonance >= 0.85`, density override `>= 0.95`, `shadow_depth > 0.75` | `core/global_workspace.py:154-172` |
| Svalbard ledger sealing | SHA-256 canonical chain + HMAC-SHA256 `.sig` (`os.fsync`) | `core/svalbard_vault.py:64-82,128-137` |
| 7D Fluidity PEDI (`metrics/pedi.py`) | `Δ_max = 0.35`, EMA `β = 0.9`, `CRITICAL_FLUIDITY = 0.60` | `metrics/pedi.py:98-108` |
| Live homeostasis coherence ($n=110$) | Mean `0.866`, std `0.032`, slope `-0.015/hr`, period `~23s` | Telemetry audit (Section 3) |
| Window-transition invalid-read rate | `31%` (`< 0.05`); degenerate anchor signature `0.16667` | `pedi.db` ($n=35$) & probe (Sections 3–4) |
