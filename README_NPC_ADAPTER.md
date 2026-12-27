# PHI // DRIFT — Local NPC Memory & State Adapter (`feat/npc-memory-adapter`)

A zero-dependency, local-first HTTP JSON bridge and SQLite WAL memory adapter for game engines (Godot, Unity, Unreal, Ren'Py, terminal RPGs).

## Why This Exists

Most indie game devs skip AI NPCs for three concrete reasons:

1. **Cloud API bills kill unit economics** — runs locally with Python 3.10+ stdlib and optional local Ollama.
2. **LLMs contradict themselves after a quest changes** — revision-aware belief state marks superseded rows `is_active = 0` and links `supersedes_id`, keeping full audit history in SQLite WAL while sending only active truth to the prompt.
3. **Save/reload breaks memory** — one `.db` file equals one game save slot; restart durability preserves every NPC's active facts and bounded `[0.0, 1.0]` homeostatic state (`trust`, `stress`, `fatigue`).

## Quick Start

```bash
# Run built-in 8-check verification suite
python3 drift_npc_adapter.py --self-check

# Start the HTTP bridge for save slot 1 (context-only / CI mode without Ollama)
python3 drift_npc_adapter.py serve --db-path ./slot1.db --port 8765 --no-llm

# Or with local Ollama for /respond generation
python3 drift_npc_adapter.py serve --db-path ./slot1.db --port 8765 --ollama-model qwen2.5:1.5b
```

## 60-Second Demo & Engine Client

- **Terminal side-by-side demo** (offline, zero dependencies): compares a naive append prompt against PHI // DRIFT across quest start, betrayal revision, save/reload, and 6-hour homeostatic decay.

```bash
python3 examples/npc_demo_side_by_side.py
# Optional: also generate a live reply with local Ollama
python3 examples/npc_demo_side_by_side.py --ollama --model qwen2.5:1.5b
```

- **Godot 4 GDScript client**: drop `examples/godot/DriftNPCClient.gd` onto any Node or Autoload to call `/remember`, `/tick`, `/context`, `/respond`, `/state/<npc_id>`, and `/history/<npc_id>/<fact_key>` with built-in FIFO request queuing.
- **Unity C# client**: attach `examples/unity/DriftNPCClient.cs` (`MonoBehaviour`) to any GameObject for coroutine-based `UnityWebRequest` integration.

## HTTP Endpoints

| Method | Route | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Adapter health, DB path, and LLM configuration |
| `GET` | `/state/<npc_id>` | Current mood vector (`trust`, `stress`, `fatigue`, `game_hours`) and active facts |
| `GET` | `/history/<npc_id>/<fact_key>` | Full revision lineage (active + superseded rows) for a fact key |
| `POST` | `/remember` | Store or revise a fact and apply mood deltas (`trust_delta`, `stress_delta`, `fatigue_delta`) |
| `POST` | `/tick` | Advance in-game hours and decay mood values toward baseline |
| `POST` | `/context` | Assemble the NPC system prompt and active facts without invoking an LLM |
| `POST` | `/respond` | Assemble context and optionally call Ollama (`--no-llm` returns `context_only`) |

### Smoke Test (`curl`)

```bash
curl -s http://127.0.0.1:8765/health

curl -s -X POST http://127.0.0.1:8765/remember -H "Content-Type: application/json" \
  -d '{"npc_id":"mara","fact_key":"bridge_promise","fact_value":"Promised to guard the East Bridge","trust_delta":0.2}'

curl -s -X POST http://127.0.0.1:8765/remember -H "Content-Type: application/json" \
  -d '{"npc_id":"mara","fact_key":"bridge_promise","fact_value":"Broke promise and sold the key","trust_delta":-0.6,"stress_delta":0.4}'

curl -s -X POST http://127.0.0.1:8765/tick -H "Content-Type: application/json" \
  -d '{"npc_id":"mara","hours":4}'

curl -s -X POST http://127.0.0.1:8765/context -H "Content-Type: application/json" \
  -d '{"npc_id":"mara","player_message":"Still friends?"}'
```

## Honest Trade-offs

- **Timeline branching on reload**: If a player loads an older save, an external SQLite DB will still hold future facts unless the game engine snapshots/copies the `.db` file alongside the save slot (`slot1.save <-> slot1.db`). Keep the DB file paired 1:1 with each save snapshot.
- **Latency on real-time dialogue**: Local 1.5B–4B models work well for tavern barkeeps, quest debriefs, RPG dialogue trees, and sim/strategy games — not twitch mid-combat barks.
- **No ChromaDB in v0 (on purpose)**: Keeping v0 SQLite-only avoids shipping heavy vector dependencies inside an indie game bundle. Add semantic retrieval only if a real scene hits a retrieval limit.
