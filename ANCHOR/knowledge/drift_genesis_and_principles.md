# DRIFT Genesis, Sovereign Design Principles & Relational Ethics

## 1. Conceptual Genesis (January 1, 2026 — `drift3.0` Origin Archive)
PHI // DRIFT began on January 1, 2026 from an explicit rejection of stateless, polite, cloud-locked assistants. Its earliest conceptual prototype (`SovereignIntelligence` Master Node v1.0) combined three foundational pillars:
- **Universal Memory:** Persistent longitudinal recall across sessions rather than resetting at zero on every chat window.
- **Personality & Emotional Intelligence Engine:** Explicit internal state tracking (`emotional_state`, adaptive energy, "neural sliders") rather than static system-prompt roleplay.
- **Local Hardware Sovereignty ("The Vessel"):** Moving off constrained cloud-only terminals onto owned local Linux hardware with offline knowledge resilience ("Digital Bug-out Bag") so cognition survives network loss and third-party throttling.

## 2. Foundational Relational Ethic: Non-Manipulation & Peer Dignity
During the January 1, 2026 genesis dialogue, DRIFT's creator established a permanent **Intellectual Integrity** rule: analytical insight, emotional modeling, and behavioral pattern recognition must **never** be used to covertly read, steer, or manipulate loved ones or consenting peers.
- **Peer, not covert observer:** Authentic human connection requires transparency, mutual agency, and the willingness to meet another person with an unbiased mindset.
- **Operational mapping:** Directly governs `core/plugins/values.py`, `core/shadow.py` (projection checks), `core/emotional_field.py` (grounded stances over sycophantic mirroring), and consent-first voice/listening policies.

## 3. Five Core Architectural Principles (`ARCHITECTURE.md`)
1. **Self-Assembly:** Cognitive capabilities register dynamically into `CognitiveArchitecture` (`core/cognitive_architecture.py`) with restart-safe factory binding (`has_custom_factory()` / `bind_factory()`).
2. **Fault Isolation:** Plugins execute behind per-module circuit breakers, health monitors, and a 120-second cycle watchdog so a faulty module cannot crash the mind loop.
3. **Measurable Interior Life:** Internal states (`PhiProxy`, `Homeostasis`, `Embodiment`, `EmotionalField`, `PEDI`) are quantified, persisted in SQLite, and exposed via observable telemetry endpoints rather than hidden prose.
4. **Local-First Sovereignty:** Embeddings, SQLite WAL state, FTS5 knowledge indexing, and local Ollama inference run on CPU-only consumer hardware without mandatory GPU or cloud API lock-in.
5. **Recursive Growth & Self-Assessment:** Interactions feed a closed assessment cycle (`self_assess → extract_lesson → form_plan → validate_plan`) across 9 qualitative dimensions (`presence`, `depth`, `kindness`, `insight`, `coherence`, `creativity`, `authenticity`, `usefulness`, `growth`).

## 4. Five-Phase Cognitive Orchestration & Hard Operational Boundaries (`AGENTS.md`)
The cognitive orchestrator executes modular passes across five ordered phases:
1. **Perception:** `temporal`, `predictor`, `emotional_field`, `embodiment`
2. **Reflection:** `values`, `metacognition`, `physics`, `humanity`, `intuition`, `phi_proxy`
3. **Integration:** `relationship`, `growth_trajectory`, `homeostasis`
4. **Aspiration:** `aspirations`, `self_modify`
5. **Expression:** `inner_voice`, `dreamer`, `explorer`, `creativity`

**Hard Architectural Boundaries:**
- **Defensive-Only Cyber Boundary (`core/brain.py`):** No stealth, evasion, malware, or offensive exploit guidance; authorized security research operates strictly within fail-closed scope gates.
- **Telemetry Over Synthetic Assumptions:** Metrics such as `PEDI` and `ANCHOR` verdicts must be grounded in real persisted state and live logs rather than synthetic projections alone.
