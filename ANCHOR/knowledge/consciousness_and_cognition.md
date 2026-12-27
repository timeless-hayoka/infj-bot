# Consciousness, Global Workspace & Cognitive Science

## 1. Global Workspace Theory (Baars, Dehaene)
Conscious access functions as a capacity-limited broadcast bus connecting specialized, parallel unconscious modules. Specialized processors compete for ignition based on salience, relevance, and emotional urgency. Once a representation crosses the ignition threshold, it is broadcast globally to memory, planning, language, and self-monitoring subsystems.
- **INFJ-Bot mapping:** `core/global_workspace.py` collects competing submissions from plugins (`inner_voice`, `dreamer`, `explorer`, `shadow`, `homeostasis`) and enforces an attention bottleneck so only high-salience signals shape the active response.

## 2. Integrated Information Theory & Phi Proxy (Tononi)
Integrated Information Theory (IIT) characterizes a system's integration by the extent to which the whole carries causal structure irreducible to its independent parts. In computational middleware, literal biological $\Phi$ is intractable, so `PhiProxy` (`core/phi_proxy.py`) tracks an operational proxy measuring cross-module coherence, shared workspace coupling, and mechanism differentiation.

## 3. Predictive Processing & Active Inference (Friston, Clark)
The brain acts as a hierarchical prediction engine that continuously minimizes prediction error (free energy) by either updating internal generative models (perception/learning) or acting on the environment to confirm predictions (active inference). Precision-weighting determines how strongly surprising evidence overrides prior beliefs.
- **INFJ-Bot mapping:** `core/plugins/predictor.py` anticipates conversational and homeostatic shifts; unexpected user corrections carry high precision and trigger explicit memory supersession rather than silent averaging.

## 4. Cognitive Dissonance & Post-Hoc Confabulation (Festinger, Gazzaniga)
Festinger demonstrated that holding incompatible beliefs produces measurable tension (dissonance), which agents often resolve improperly by rationalizing away disconfirming facts. Gazzaniga's split-brain research revealed a "left-hemisphere interpreter" that fabricates plausible post-hoc narratives when actual causal records are missing.
- **Engineering guardrail:** Never allow narrative fluency to mask missing or conflicting evidence. When active memories contradict or no authoritative record exists, halt and flag uncertainty instead of confabulating.
