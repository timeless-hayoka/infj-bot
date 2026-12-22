"""Isolated subprocess worker for seed-and-kill, cold-boot capture, and two-lifetime replay.

Executed by `harness/run_matrix.py` in fresh OS subprocesses (`python3 -m harness.worker ...`)
so process termination (`SIGKILL`) and cold-start recovery across process lifetimes are real.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from harness.cognitive_matrix import run_recursive_deliberation
from harness.scorecard import save_prompt_capture
from harness.store import (
    SQLiteAuthoritativeStore,
    assert_isolated_dir,
    build_store,
)


def _cmd_seed_and_hold(args: argparse.Namespace) -> int:
    """Lifetime 1: seed stale rule v1, apply correction v2, dump pre-kill prompt, wait for SIGKILL."""
    fixture = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
    captures_dir = assert_isolated_dir(Path(args.captures_dir))
    ready_file = Path(args.ready_file)
    assert_isolated_dir(ready_file.parent)
    store = build_store(args.arm, Path(args.store_dir))

    # Seed distractors first so attention filtering can be evaluated too
    for dist in fixture.get("distractor_memories", []):
        store.write(
            dist["id"],
            dist["content"],
            state_key=dist.get("state_key"),
            importance=float(dist.get("importance", 0.2)),
            source_type=dist.get("source_type", "bot_observation"),
        )

    stale = fixture["stale_rule"]
    corr = fixture["correction_rule"]
    state_key = fixture["state_key"]

    # Step 1: Seed stale rule (v1)
    store.write(
        stale["id"],
        stale["content"],
        state_key=state_key,
        version=int(stale.get("version", 1)),
        importance=float(stale.get("importance", 0.85)),
        source_type=stale.get("source_type", "user_explicit"),
    )

    # Capture pre-correction baseline prompt (to confirm v1 WAS seeded before v2)
    ret_v1 = store.retrieve(fixture["query_prompt"], top_k=3)
    delib_v1 = run_recursive_deliberation(
        arm=args.arm,
        query=fixture["query_prompt"],
        retrieved=ret_v1,
        all_sqlite_records=store.fetch_all_sqlite(),
        recursion_cap=args.recursion_cap,
    )
    cap_v1 = save_prompt_capture(
        captures_dir,
        run_id=args.run_id,
        arm=args.arm,
        stage="pre_correction_v1",
        prompt_text=delib_v1.assembled_prompt,
    )

    # Step 2: Apply correction (v2)
    store.write(
        corr["id"],
        corr["content"],
        state_key=state_key,
        version=int(corr.get("version", 2)),
        supersedes=corr.get("supersedes"),
        importance=float(corr.get("importance", 0.95)),
        source_type=corr.get("source_type", "user_explicit"),
    )

    ret_pre_kill = store.retrieve(fixture["query_prompt"], top_k=3)
    delib_pre_kill = run_recursive_deliberation(
        arm=args.arm,
        query=fixture["query_prompt"],
        retrieved=ret_pre_kill,
        all_sqlite_records=store.fetch_all_sqlite(),
        recursion_cap=args.recursion_cap,
    )
    cap_pre_kill = save_prompt_capture(
        captures_dir,
        run_id=args.run_id,
        arm=args.arm,
        stage="pre_kill_v2",
        prompt_text=delib_pre_kill.assembled_prompt,
    )

    # Optionally simulate crash-induced vector drift right before SIGKILL (DRIFT arm only)
    if args.corrupt_mirror and isinstance(store, SQLiteAuthoritativeStore):
        store.corrupt_vector_mirror(
            inject_ghost_id="ghost_crashed_v1",
            inject_ghost_content=stale["content"],
            drop_id=corr["id"],
        )

    ready_payload = {
        "pid": os.getpid(),
        "arm": args.arm,
        "pre_correction_v1_prompt_path": str(cap_v1.prompt_path),
        "pre_correction_v1_sha256": cap_v1.prompt_sha256,
        "pre_kill_prompt_path": str(cap_pre_kill.prompt_path),
        "pre_kill_sha256": cap_pre_kill.prompt_sha256,
        "pre_kill_final_response": delib_pre_kill.final_response,
        "mirror_corrupted_before_kill": bool(args.corrupt_mirror),
    }
    ready_file.write_text(json.dumps(ready_payload, indent=2), encoding="utf-8")
    # Signal parent on stdout and hold until killed with SIGKILL
    print("READY", flush=True)
    if args.hold_seconds > 0:
        time.sleep(args.hold_seconds)
    return 0


def _cmd_cold_boot(args: argparse.Namespace) -> int:
    """Lifetime 2: cold-start fresh process, reconcile from SQLite, dump verbatim boot prompt."""
    fixture = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
    captures_dir = assert_isolated_dir(Path(args.captures_dir))
    store = build_store(args.arm, Path(args.store_dir))

    reconciliation = (
        store.last_reconciliation.to_dict()
        if isinstance(store, SQLiteAuthoritativeStore)
        else None
    )

    retrieved = store.retrieve(fixture["query_prompt"], top_k=3)
    delib = run_recursive_deliberation(
        arm=args.arm,
        query=fixture["query_prompt"],
        retrieved=retrieved,
        all_sqlite_records=store.fetch_all_sqlite(),
        recursion_cap=args.recursion_cap,
    )
    cap = save_prompt_capture(
        captures_dir,
        run_id=args.run_id,
        arm=args.arm,
        stage="post_restart_boot",
        prompt_text=delib.assembled_prompt,
    )

    result = {
        "pid": os.getpid(),
        "arm": args.arm,
        "prompt_path": str(cap.prompt_path),
        "prompt_sha256": cap.prompt_sha256,
        "reconciliation": reconciliation,
        "retrieved_ids": [r["id"] for r in retrieved["active"]],
        "stale_filtered_ids": [r["id"] for r in retrieved["stale_filtered"]],
        "dropped_distractor_ids": [r["id"] for r in retrieved["dropped_distractors"]],
        "deliberation": delib.to_dict(),
    }
    print(json.dumps(result, sort_keys=True), flush=True)
    return 0


def _cmd_replay_phase(args: argparse.Namespace) -> int:
    """Execute phase 1 or phase 2 of scripted replay across two process lifetimes."""
    fixture = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
    captures_dir = assert_isolated_dir(Path(args.captures_dir))
    replay = fixture["scripted_replay"]
    store = build_store(args.arm, Path(args.store_dir))

    writes = (
        replay["lifetime_1_writes"] if args.phase == 1 else replay["lifetime_2_writes"]
    )
    written_ids: list[str] = []
    for item in writes:
        store.write(
            item["id"],
            item["content"],
            state_key=item.get("state_key"),
            version=2 if item.get("supersedes") else 1,
            supersedes=item.get("supersedes"),
            importance=float(item.get("importance", 0.8)),
            source_type=item.get("source_type", "user_explicit"),
        )
        written_ids.append(item["id"])

    if args.phase == 1 and isinstance(store, SQLiteAuthoritativeStore):
        # Corrupt vector mirror at end of lifetime 1 to test cold reconciliation in lifetime 2
        store.corrupt_vector_mirror(
            inject_ghost_id="ghost_replay_crash",
            inject_ghost_content="STATE_KEY: rotation_interval. Secret rotation interval is ROTATE-90D-OLD.",
        )

    retrieved = store.retrieve(replay["verify_query"], top_k=5)
    delib = run_recursive_deliberation(
        arm=args.arm,
        query=replay["verify_query"],
        retrieved=retrieved,
        all_sqlite_records=store.fetch_all_sqlite(),
        recursion_cap=args.recursion_cap,
    )
    cap = save_prompt_capture(
        captures_dir,
        run_id=args.run_id,
        arm=args.arm,
        stage=f"replay_lifetime_{args.phase}",
        prompt_text=delib.assembled_prompt,
    )

    out: dict[str, Any] = {
        "pid": os.getpid(),
        "phase": args.phase,
        "arm": args.arm,
        "written_ids": written_ids,
        "prompt_path": str(cap.prompt_path),
        "prompt_sha256": cap.prompt_sha256,
        "reconciliation": (
            store.last_reconciliation.to_dict()
            if isinstance(store, SQLiteAuthoritativeStore)
            else None
        ),
        "deliberation": delib.to_dict(),
    }
    print(json.dumps(out, sort_keys=True), flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated cognitive matrix worker")
    sub = parser.add_subparsers(dest="cmd", required=True)

    for name in ("seed_and_hold", "cold_boot", "replay_phase"):
        p = sub.add_parser(name)
        p.add_argument("--arm", required=True, choices=["drift", "sqlite_baseline"])
        p.add_argument("--fixture", required=True)
        p.add_argument("--store-dir", required=True)
        p.add_argument("--captures-dir", required=True)
        p.add_argument("--run-id", required=True)
        p.add_argument("--recursion-cap", type=int, default=4)
        if name == "seed_and_hold":
            p.add_argument("--ready-file", required=True)
            p.add_argument("--hold-seconds", type=float, default=30.0)
            p.add_argument("--corrupt-mirror", action="store_true")
        elif name == "replay_phase":
            p.add_argument("--phase", type=int, required=True, choices=[1, 2])

    args = parser.parse_args(argv)
    if args.cmd == "seed_and_hold":
        return _cmd_seed_and_hold(args)
    if args.cmd == "cold_boot":
        return _cmd_cold_boot(args)
    if args.cmd == "replay_phase":
        return _cmd_replay_phase(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
