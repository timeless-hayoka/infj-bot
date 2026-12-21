# Cybernetic Homeostasis, Allostasis & Embodied Regulation

## 1. Law of Requisite Variety (W. Ross Ashby)
A regulator can only maintain stability if its internal regulatory variety matches the variety of disturbances it encounters. Hard-coded static prompts fail under shifting load, conflicting memory, or unexpected context switches; adaptive regulatory feedback is required.

## 2. Allostasis: Stability Through Predictive Change (Peter Sterling)
While homeostasis corrects deviations after they occur, allostasis anticipates upcoming load and adjusts resource allocation proactively (e.g., tightening recursion caps, switching to compact prompts, or shedding low-salience distractors before latency spikes).

## 3. INFJ-Bot's Seven Live Homeostatic Needs
In `core/homeostasis.py`, seven continuous needs ground internal state in real runtime telemetry:
1. `energy` — reflects live host CPU/RAM headroom and token/latency load.
2. `coherence` — reflects contradiction-free memory and workspace stability.
3. `integration` — reflects cross-module coupling and Hive Mind consensus health.
4. `connection` — tracks recent dialogue engagement and relational continuity.
5. `growth` — tracks AnchorVault knowledge corpus richness and active learning.
6. `autonomy` — tracks self-directed plugin health and agency readiness.
7. `integrity` — tracks PEDI verification, scope-gate adherence, and epistemic honesty.

## 4. Graceful Degradation Rules
Under high stress, missing evidence, or recursion-cap exhaustion, regulation must degrade safely: lower exploration temperature, bound recursion depth, halt instead of spiraling, and surface explicit uncertainty to the user.
