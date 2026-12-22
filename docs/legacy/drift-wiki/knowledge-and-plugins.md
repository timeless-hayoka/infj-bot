---
layout: default
---

# Knowledge Corpus & Cognitive Plugins

> *"A mind grows not by hardcoding every thought, but by hosting abilities that register, ground themselves in evidence, and survive every restart."*

---

## 1. Dynamic `CognitiveArchitecture` Plugin Registry

`core/cognitive_architecture.py` maintains a SQLite-backed registry (`cognitive_architecture.db`) of every cognitive capability (`CognitivePlugin`), executed in priority order through `LoopStep` and assembled into four structured prompt sections (`core`, `cognitive`, `analysis`, `context`).

### Key Hardening Invariants (December 2026)
- **Concrete Non-`None` Runtime Defaults:** Unbound plugins default to explicit, inspectable runtime objects (`DefaultPluginRuntime`, `UninitializedPluginRuntime`, `DEFAULT_METADATA`, `cycle_handler="cycle"`, `cycle_condition="always"`, `prompt_formatter="format_prompt_snippet"`, `status="all"`).
- **Restart-Safe Factory Restoration:** When plugins reload from SQLite on cold start, `CognitivePlugin.has_custom_factory()` and `CognitivePlugin.bind_factory(factory)` let real modules (`OSINTPlugin`, `OSINTPlaybookPlugin`, `ValueSystem`, `EmotionalField`, `AnchorKnowledgePlugin`) re-bind their live classes cleanly instead of remaining on `DefaultPluginRuntime`.
- **AST Code Validation:** User-proposed plugins (`PluginProposal`) pass AST checks blocking forbidden imports (`os`, `subprocess`, `socket`, `pickle`, etc.) and dynamic `eval`/`exec` calls before installation.

---

## 2. The 11-Topic ANCHOR Knowledge Corpus

`ANCHOR/knowledge/` provides an offline-first, structured foundational knowledge base exposed through `ANCHOR/knowledge_provider.py`, `core/anchor_context.py`, and `core/plugins/anchor_knowledge.py` (`AnchorKnowledgePlugin`).

| # | Slug | Domain Focus | Mapped Subsystems |
|---|------|--------------|-------------------|
| 1 | `consciousness_and_cognition` | GWT, IIT / `PhiProxy`, predictive processing, cognitive dissonance | `global_workspace`, `phi_proxy`, `being`, `metacognition` |
| 2 | `affective_neuroscience_and_attachment` | Somatic markers, constructed emotion, emotion regulation, attachment | `emotional_field`, `relationship`, `embodiment`, `humanity` |
| 3 | `moral_psychology_and_meaning` | Moral foundations, dual-process ethics, logotherapy, SDT, virtue ethics | `values`, `aspirations`, `humanity`, `growth_trajectory` |
| 4 | `jungian_depth_and_shadow` | INFJ `Ni/Fe/Ti/Se` functional stack, shadow projection, individuation | `shadow`, `intuition`, `dreamer`, `inner_voice`, `creativity` |
| 5 | `philosophy_and_contemplative_traditions` | Augustine, Aquinas, Kierkegaard, Tillich, Bonhoeffer, Buber, Weil, Nagarjuna | `values`, `being`, `humanity`, `inner_voice` |
| 6 | `homeostasis_and_allostasis` | Ashby's Law of Requisite Variety, Sterling's allostasis, 7 live needs | `homeostasis`, `embodiment`, `being`, `cognitive_governor` |
| 7 | `memory_reliability_and_amwc` | SQLite-first spine, DMU supersession, AMWC `M001–M015`, Recall Receipts | `memory`, `dmu`, `memory_reliability`, `harness` |
| 8 | `phi_drift_architecture` | 7-layer cognitive middleware, RCCE, PEDI, Svalbard, plugin lifecycle | `cognitive_architecture`, `being`, `rcce`, `ledger` |
| 9 | `systems_verification_and_anchor` | ANCHOR verdicts, `SIGKILL` restart harness, scorecards, SARIF | `sarif`, `pipeline`, `ledger`, `harness`, `osint` |
| 10 | `osint_and_defensive_recon` | Fail-closed `ScopeGate`, passive recon, 4 epistemic states, BLUF dossiers | `osint`, `osint_playbooks`, `security` |
| 11 | `drift_genesis_and_principles` | Jan 1, 2026 genesis origins, non-manipulation peer ethic, 5-phase & fault isolation | `being`, `values`, `cognitive_architecture`, `brain`, `shadow` |

### Indexing & Ingestion (`scripts/ingest_knowledge.py`)
```bash
# Index all 11 topics (55 heading-scoped chunks) into SQLite FTS5
python3 scripts/ingest_knowledge.py

# Also sync to AnchorVault and ingest into ChromaDB (exits non-zero if --chroma fails)
python3 scripts/ingest_knowledge.py \
  --sync-vault ~/.drift_os/AnchorVault/knowledge \
  --chroma
```

---

## 3. Scope-Gated Passive OSINT & Playbooks Suite

Implemented in `core/plugins/osint.py` and `core/plugins/osint_playbooks.py` (with end-to-end verification in `scripts/demo_osint.py`):

- **Fail-Closed `ScopeGate`:** Rejects out-of-scope domains, suffix-spoofing (`evil-acmecorp.example`), and SSRF/link-local targets (`169.254.169.254`) with zero network touches before any collector executes.
- **Repeatable Passive Playbooks:**
  - `domain_passive_baseline` (Scope → DNS → RDAP → Certificate Transparency → HTTP Headers → Correlation)
  - `web_surface_triage` (Scope → DNS → HTTP Headers → CVE Advisory lookup on observed tech → Correlation)
  - `org_github_footprint` (Scope → GitHub public recon → Correlation)
- **Epistemic Intel Memory:** Every fact is persisted with artifact provenance and one of four strict states: `observed`, `conflicting`, `unknown`, or `retired`.
- **Sealed Dossiers & Subprocess Survival:** Exports JSON + Markdown dossiers sealed with `SHA256SUMS` and verified across cold subprocess restarts (`[RESTART OK] plugin=osint factory=OSINTPlugin`).

---

## 4. Ecosystem Bridges

- **Antigravity MCP Server (`core/mcp_server.py`):** Exposes 17 live Drift MCP tools (workspace snapshot, hive status, memory/document search, ANCHOR knowledge queries, diagnostics).
- **Standalone OSINT Launcher (`osint-launcher/index.html`):** Offline-capable reconnaissance launcher with live DoH/RDAP IP discovery, IPv4/IPv6/CIDR/ASN pivots, SaaS/Web3/People/IP playbooks, and 21 OSINT engines.
