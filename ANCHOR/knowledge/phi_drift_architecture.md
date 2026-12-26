# PHI//DRIFT 7-Layer Cognitive Middleware & RCCE

## 1. Seven-Layer Cognitive Flow
PHI//DRIFT structures an agent turn across seven verifiable stages:
1. **Perception & Input Classification:** Parses user intent, detects corrections, and gates unsafe or out-of-scope actions.
2. **Memory Retrieval:** Queries authoritative SQLite + vector mirror with condition isolation (`C0_stateless`, `C1_ablated`, `T_full_rcce`).
3. **DMU Evaluation & Supersession:** Filters retired/stale facts, surfaces unresolved contradictions, and ranks active evidence by salience.
4. **Homeostasis & PEDI Regulation:** Computes live regulatory state and checks PEDI continuity bounds against longitudinal drift.
5. **Global Workspace Decision:** Applies the attention bottleneck across competing plugin signals (`core/global_workspace.py`).
6. **Isolated Model Synthesis:** Generates responses without unapproved conversation history or hidden state leakage (`core/rcce_routing.py:generate_rcce_isolated`).
7. **Outcome Evaluation & Persistent Strategy State:** Audits claims against active evidence, persists verified updates idempotently (`tx_id`), and updates strategy state across restarts.

## 2. Recursive Cognitive Continuity & Strategy Adaptation (RCCE)
RCCE tests whether persistent structured feedback—carried across process restarts without modifying model weights—improves decision accuracy and token efficiency under matched experimental controls (`C0_stateless` vs. `C1_ablated` vs. `T_full_rcce`).

## 3. Dynamic CognitiveArchitecture Registry
`core/cognitive_architecture.py` provides a SQLite-backed plugin registry where every cognitive ability (`CognitivePlugin`) carries concrete defaults (`cycle_handler="cycle"`, `cycle_condition="always"`, `prompt_formatter="format_prompt_snippet"`, `instance_factory=default_instance_factory`), executes through `LoopStep`, and contributes structured prompt sections (`core`, `cognitive`, `analysis`, `context`).
