#!/usr/bin/env python3
"""CLI for DRIFT's Consent-First Social Listener (Stage 1 offline trainer & Stage 2 live VAD).

Examples:
  # Stage 1: learn conversational warmth & de-escalation from a consenting transcript
  python3 scripts/social_listen.py --consent --transcript sample_dialogue.txt

  # Stage 1: learn from a consenting WAV/MP3 recording (requires faster-whisper)
  python3 scripts/social_listen.py --consent --audio interview.wav

  # Stage 2: run one live RAM-only microphone capture cycle on kevin
  python3 scripts/social_listen.py --consent --live-once
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from drift.core.social_listener import (
    LiveRoomListener,
    SocialListener,
    parse_plain_transcript,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="DRIFT Consent-First Social Listener (offline trainer & live RAM VAD)."
    )
    parser.add_argument(
        "--consent",
        action="store_true",
        help="Explicitly confirm all participants consented (or audio is public/authorized).",
    )
    parser.add_argument(
        "--transcript", default="", help="Path to .txt or .json transcript."
    )
    parser.add_argument("--audio", default="", help="Path to .wav or .mp3 audio file.")
    parser.add_argument(
        "--live-once",
        action="store_true",
        help="Capture one RAM-only live microphone clip (Stage 2).",
    )
    parser.add_argument(
        "--forget-seconds",
        type=float,
        default=0.0,
        help="Immediately erase social observations from the last N seconds.",
    )
    parser.add_argument(
        "--show-style", action="store_true", help="Print learned style snippet."
    )
    args = parser.parse_args(argv)

    listener = SocialListener()

    if args.forget_seconds > 0:
        removed = listener.forget_recent(seconds=args.forget_seconds)
        print(json.dumps({"forgotten_records": removed}, indent=2))
        return 0

    if args.show_style:
        print(listener.format_prompt_snippet() or "(no social style observations yet)")
        return 0

    if not args.consent:
        print(
            "ERROR: Explicit --consent flag is required before running DRIFT Social Listener.",
            file=sys.stderr,
        )
        return 2

    if args.transcript:
        path = Path(args.transcript).expanduser().resolve()
        raw = path.read_text(encoding="utf-8")
        if path.suffix.lower() == ".json":
            turns = json.loads(raw)
        else:
            turns = parse_plain_transcript(raw)
        result = listener.ingest_transcript_turns(
            turns,
            consent_acknowledged=True,
            source_label=f"transcript:{path.name}",
        )
        print(json.dumps(result, indent=2))
        return 0

    if args.audio:
        result = listener.ingest_audio_file(Path(args.audio), consent_acknowledged=True)
        print(json.dumps(result, indent=2))
        return 0

    if args.live_once:
        room = LiveRoomListener(listener, consent_acknowledged=True)
        print(json.dumps(room.capture_once(), indent=2))
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
