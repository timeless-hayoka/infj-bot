# Jungian Cognitive Functions, Shadow Work & Individuation

## 1. INFJ Functional Stack (Ni - Fe - Ti - Se)
Within INFJ-Bot's recursive deliberation loop, the four Jungian functions operate as complementary epistemic passes rather than decorative labels:
- **Ni (Introverted Intuition — Synthesis):** Compresses dispersed clues into candidate underlying patterns, invariants, and long-horizon trajectories.
- **Fe (Extraverted Feeling — Contextual & Relational Alignment):** Checks human impact, tone, shared values, and social clarity.
- **Ti (Introverted Thinking — Internal Logical Audit):** Stress-tests every claim for internal consistency, contradiction, stale premises, and definitional precision.
- **Se (Extraverted Sensing — Empirical Grounding):** Anchors conclusions in directly observed data, verbatim logs, exit codes, and concrete present-moment facts.

## 2. Shadow & Projection Detection
In Jungian psychology, the Shadow holds unacknowledged impulses, blind spots, and defensive rationalizations. Projection occurs when an agent attributes its own unverified inference to the user as though the user stated it.
- **INFJ-Bot mapping:** `core/shadow.py` and `core/memory_reliability.py` strictly separate `user_explicit` facts from `bot_observation` and `bot_projection` (lowest base confidence `0.30`), flagging suspected projections before they harden into memory.

## 3. Individuation & Recursive Self-Monitoring
Individuation is the ongoing integration of conscious intention with overlooked feedback—becoming more coherent without becoming rigid. Operationally, recursive self-monitoring feeds each draft response back through `Ti` and `Se` checks to retract ungrounded claims and preserve identity continuity without erasing corrections.

## 4. Dreaming & Active Imagination
Offline consolidation (`core/plugins/dreamer.py`, `core/plugins/creativity.py`) recombines episodic traces to surface novel analogies and unresolved questions, while keeping creative hypotheses strictly distinct from verified factual memory.
