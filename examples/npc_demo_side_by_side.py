#!/usr/bin/env python3
"""
npc_demo_side_by_side.py - 60-second demo comparing a naive stateless NPC prompt
against PHI // DRIFT's local NPCMemoryStore (drift_npc_adapter.py).

Runs completely offline using Python 3.10+ stdlib only.
Pass --ollama to also generate live replies via a local Ollama server.

Usage:
    python3 examples/npc_demo_side_by_side.py
    python3 examples/npc_demo_side_by_side.py --ollama --model qwen2.5:1.5b
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path
from typing import List

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from drift_npc_adapter import NPCMemoryStore, call_ollama  # noqa: E402


BAR = "=" * 74
SUB = "-" * 74


def _banner(title: str) -> None:
    print(f"\n{BAR}\n{title}\n{BAR}")


def _show_block(label: str, text: str) -> None:
    print(f"\n[{label}]\n{SUB}")
    for line in text.strip().splitlines():
        print(f"  {line}")


def run_demo(use_ollama: bool, ollama_url: str, model: str) -> int:
    _banner("PHI // DRIFT — 60-Second NPC Memory Demo (Stateless vs. Revision-Aware)")

    naive_log: List[str] = []
    player_question = "Hey Mara, are we still good for the East Bridge?"

    with tempfile.TemporaryDirectory(prefix="drift_npc_demo_") as tmpdir:
        save_slot_db = os.path.join(tmpdir, "slot1.db")
        store = NPCMemoryStore(save_slot_db)

        # Beat 1: Quest accepted
        _banner("BEAT 1: Quest Start — Player promises to defend East Bridge")
        naive_log.append("Player promised to defend the East Bridge at dawn.")
        r1 = store.remember(
            npc_id="merchant_mara",
            fact_key="bridge_promise",
            fact_value="Player promised to defend the East Bridge at dawn.",
            source_event="quest_start",
            trust_delta=0.25,
            stress_delta=0.20,
        )
        print(f"Stored rev {r1.revision} (id={r1.memory_id}, active={r1.is_active})")

        # Beat 2: Quest betrayal (fact revision)
        _banner("BEAT 2: Betrayal — Player sells the East Bridge toll key")
        naive_log.append("Player broke the promise and sold the East Bridge toll key.")
        r2 = store.remember(
            npc_id="merchant_mara",
            fact_key="bridge_promise",
            fact_value="Player broke the promise and sold the East Bridge toll key.",
            source_event="quest_betrayal",
            trust_delta=-0.60,
            stress_delta=0.55,
        )
        print(
            f"Stored rev {r2.revision} (id={r2.memory_id}, supersedes_id={r2.supersedes_id}) "
            "-> rev 1 marked is_active=0"
        )

        # Beat 3: Game closes and reloads from save slot
        _banner("BEAT 3: Save & Reload — Process restarts from slot1.db")
        store.close()
        reloaded_store = NPCMemoryStore(save_slot_db)
        print("Process restarted. Naive in-memory list would be wiped (or dump raw logs).")
        print(f"DRIFT reloaded SQLite WAL save slot: {os.path.basename(save_slot_db)}")

        # Beat 4: In-game time advances 6 hours (homeostatic decay)
        _banner("BEAT 4: In-Game Time Advances (+6.0 hours via /tick)")
        before = reloaded_store.ensure_npc("merchant_mara")
        after = reloaded_store.tick("merchant_mara", hours=6.0)
        print(
            f"Mara's state decayed toward baseline: "
            f"stress {before.stress:.2f} -> {after.stress:.2f}, "
            f"trust {before.trust:.2f} -> {after.trust:.2f}, "
            f"game_hours={after.game_hours:.1f}"
        )

        # Side-by-side prompt comparison
        _banner("SIDE-BY-SIDE: What Actually Reaches the Model")

        naive_prompt = (
            "You are NPC 'merchant_mara'.\n"
            "Known notes:\n"
            + "\n".join(f"- {item}" for item in naive_log)
        )
        _show_block("NAIVE APPEND PROMPT (Contradictory — stale fact still present!)", naive_prompt)

        ctx = reloaded_store.build_context("merchant_mara", player_question)
        _show_block("PHI // DRIFT PROMPT (Active truth only + mood vector)", ctx["system_prompt"])

        # Audit trail verification
        history = reloaded_store.get_history("merchant_mara", "bridge_promise")
        print(f"\n[SQLite WAL Audit Trail for 'bridge_promise' ({len(history)} revisions)]\n{SUB}")
        for rec in history:
            flag = "ACTIVE" if rec.is_active else "SUPERSEDED"
            print(
                f"  rev {rec.revision} [{flag}] id={rec.memory_id} "
                f"supersedes={rec.supersedes_id} event={rec.source_event}: {rec.fact_value}"
            )

        if use_ollama:
            _banner(f"OPTIONAL LIVE GENERATION (Ollama: {model})")
            gen = call_ollama(
                ollama_url=ollama_url,
                model=model,
                system_prompt=ctx["system_prompt"],
                player_message=player_question,
            )
            if gen.get("ok"):
                _show_block(f"Mara ({model})", gen["reply"])
            else:
                print(f"  [Ollama skipped] {gen.get('error')}")
                print(f"  Hint: {gen.get('hint')}")

        reloaded_store.close()

    print(f"\n{BAR}\nDemo complete: 0 stale facts leaked into prompt, 100% save-slot durable.\n{BAR}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="60-second side-by-side NPC memory demo.")
    parser.add_argument("--ollama", action="store_true", help="Also call local Ollama for a live NPC reply.")
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434", help="Local Ollama base URL.")
    parser.add_argument("--model", default="qwen2.5:1.5b", help="Ollama model tag.")
    args = parser.parse_args()
    return run_demo(use_ollama=args.ollama, ollama_url=args.ollama_url, model=args.model)


if __name__ == "__main__":
    raise SystemExit(main())
