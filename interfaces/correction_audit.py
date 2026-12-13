"""Derive reviewable correction rules and inspect INFJ-Bot's local SQLite state."""

import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from argparse import ArgumentTypeError
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, datetime, timezone
from itertools import combinations
from pathlib import Path

DATABASES = ("being.db", "homeostasis.db", "nexus.db")
STOPWORDS = frozenset(
    [
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "your",
        "have",
        "what",
        "when",
        "where",
        "which",
        "about",
        "just",
        "make",
        "help",
        "need",
        "want",
        "code",
        "script",
        "bot",
        "use",
        "using",
    ]
)
DEMO_EVENTS = (
    {
        "interaction_id": "demo-1",
        "user_prompt": "SQLite WAL restart",
        "topic": "sqlite",
    },
    {
        "interaction_id": "demo-2",
        "user_prompt": "SQLite WAL check",
        "topic": "sqlite",
        "user_correction": "Read and report the current journal mode.",
        "correction_key": "journal-mode",
    },
    {"interaction_id": "demo-3", "user_prompt": "SQLite recovery", "topic": "sqlite"},
)


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise ArgumentTypeError("enter a whole number of at least 1") from exc
    if number < 1:
        raise ArgumentTypeError("enter a whole number of at least 1")
    return number


def configure_parser(parser) -> None:
    """Define arguments for the existing drift memory command."""
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--input", type=Path, help="Read operator-supplied interaction JSONL."
    )
    source.add_argument(
        "--demo", action="store_true", help="Use synthetic interactions."
    )
    parser.add_argument(
        "--state-dir", type=Path, help="Directory containing INFJ-Bot state databases."
    )
    parser.add_argument(
        "--rules-output",
        required=True,
        type=Path,
        help="Write the rule report to this .json file.",
    )
    parser.add_argument(
        "--audit-log",
        required=True,
        type=Path,
        help="Append audit lines to this .log file.",
    )
    parser.add_argument(
        "--bot-name", default="infj-bot", help="Bot label for the report."
    )
    parser.add_argument("--anchor-id", help="Optional operator-supplied anchor label.")
    parser.add_argument("--topic-threshold", type=positive_int, default=3)
    parser.add_argument("--correction-threshold", type=positive_int, default=1)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate input and output paths without writing reports.",
    )


def _topic(prompt: str) -> str:
    tokens = re.findall(r"[a-z0-9_#-]{3,}", prompt.casefold())
    counts = Counter(token for token in tokens if token not in STOPWORDS)
    top = sorted(counts, key=lambda token: (-counts[token], token))[:2]
    return "_".join(top) or "general_system"


def _text(record: dict, key: str, *, required: bool = False) -> str:
    value = record.get(key, "")
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError(f"{key} must be {'a non-empty' if required else 'a'} string")
    return value.strip()


def read_events(source: Path | None) -> list[dict[str, str]]:
    """Load JSONL in chronological order and reject duplicate interaction IDs."""
    if source is None:
        return [dict(event) for event in DEMO_EVENTS]
    events = []
    seen = set()
    with source.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
                if not isinstance(raw, dict):
                    raise TypeError("expected one JSON object")
                event_id = _text(raw, "interaction_id", required=True)
                if event_id in seen:
                    raise ValueError("interaction_id must be unique")
                prompt = _text(raw, "user_prompt", required=True)
                topic = _text(raw, "topic").casefold() or _topic(prompt)
                correction = _text(raw, "user_correction")
                key = _text(raw, "correction_key").casefold() or topic
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{source}:{line_number}: {exc}") from exc
            seen.add(event_id)
            events.append(
                {
                    "interaction_id": event_id,
                    "topic": topic,
                    "user_correction": correction,
                    "correction_key": key,
                }
            )
    if not events:
        raise ValueError(f"{source}: provide at least one interaction")
    return events


def _rule_id(rule_type: str, *identity: str) -> str:
    digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]
    return f"{rule_type}_{digest}"


def derive_rules(
    events: list[dict[str, str]], topic_threshold: int, correction_threshold: int
) -> list[dict]:
    topic_events = defaultdict(list)
    corrections = defaultdict(list)
    correction_counts = Counter()
    for event in events:
        topic = event["topic"]
        topic_events[topic].append(event["interaction_id"])
        if event.get("user_correction"):
            corrections[topic, event["correction_key"]].append(event)
            correction_counts[topic] += 1

    rules = []
    for (topic, key), entries in sorted(corrections.items()):
        if len(entries) >= correction_threshold:
            latest = entries[-1]
            rules.append(
                {
                    "rule_id": _rule_id("CORRECTION_AVOIDANCE", topic, key),
                    "rule_type": "CORRECTION_AVOIDANCE",
                    "topic": topic,
                    "correction_key": key,
                    "directive": latest["user_correction"],
                    "evidence_count": len(topic_events[topic]),
                    "correction_count": len(entries),
                    "weight": 2.5 + 0.5 * len(entries),
                    "source_interaction_ids": [latest["interaction_id"]],
                }
            )

    for topic, ids in sorted(topic_events.items()):
        if len(ids) >= topic_threshold:
            corrected = correction_counts[topic]
            rules.append(
                {
                    "rule_id": _rule_id("TOPIC_FOCUS", topic),
                    "rule_type": "TOPIC_FOCUS",
                    "topic": topic,
                    "directive": "State assumptions, check relevant schemas, and cite verifiable evidence.",
                    "evidence_count": len(ids),
                    "correction_count": corrected,
                    "weight": 1.0 + 0.25 * len(ids) + 0.75 * corrected,
                    "source_interaction_ids": ids[-5:],
                }
            )
    return sorted(
        rules,
        key=lambda rule: (
            rule["rule_type"] != "CORRECTION_AVOIDANCE",
            -rule["weight"],
            rule["rule_id"],
        ),
    )


def _audit_database(path: Path) -> dict:
    if not path.exists():
        return {"integrity": "missing", "journal_mode": None}
    if not path.is_file():
        return {
            "integrity": "error",
            "journal_mode": None,
            "detail": "expected a regular SQLite file",
        }
    try:
        with closing(
            sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
        ) as db:
            result = db.execute("PRAGMA integrity_check").fetchall()
            (mode,) = db.execute("PRAGMA journal_mode").fetchone()
    except sqlite3.Error as exc:
        return {"integrity": "error", "journal_mode": None, "detail": str(exc)}
    integrity = "ok" if result == [("ok",)] else "failed"
    return {"integrity": integrity, "journal_mode": mode}


def _check_paths(args, state_dir: Path) -> None:
    if state_dir.exists() and not state_dir.is_dir():
        raise ValueError("--state-dir must point to a directory")
    outputs = (
        ("--rules-output", args.rules_output, ".json"),
        ("--audit-log", args.audit_log, ".log"),
    )
    protected = [
        state_dir / f"{name}{suffix}"
        for name in DATABASES
        for suffix in ("", "-wal", "-shm", "-journal")
    ]
    if args.input is not None:
        protected.append(args.input)
    paths_to_compare = [(a[1], b[1]) for a, b in combinations(outputs, 2)]
    for flag, path, suffix in outputs:
        if (
            path.suffix.lower() != suffix
            or path.is_symlink()
            or (path.exists() and not path.is_file())
        ):
            raise ValueError(
                f"{flag} must be a regular {suffix} path, for example ./audit/report{suffix}"
            )
        paths_to_compare.extend((path, other) for other in protected)
        parent = path.parent
        while not parent.exists():
            parent = parent.parent
        if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
            raise ValueError(f"{flag} requires a writable directory: {parent}")
        if path.exists() and not os.access(path, os.W_OK):
            raise ValueError(f"{flag} is not writable: {path}")
    for output, other in paths_to_compare:
        if output.resolve() == other.resolve() or (
            output.exists() and other.exists() and output.samefile(other)
        ):
            raise ValueError(
                f"output {output} aliases another output, the input, or a state database"
            )


def _timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _write_report(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(report, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run(args, state_dir: Path) -> int:
    """Run the audit and export a report for manual review."""
    try:
        for flag, value in (
            ("--bot-name", args.bot_name),
            ("--anchor-id", args.anchor_id),
        ):
            if value is not None and (
                not value.strip() or re.fullmatch(r"\[.*\]", value.strip())
            ):
                raise ValueError(
                    f"{flag} needs a non-empty label without placeholder brackets"
                )
        _check_paths(args, state_dir)
        events = read_events(args.input)
        if args.check:
            print(
                f"Self-check passed for {len(events)} interactions and both output paths."
            )
            return 0

        rules = derive_rules(events, args.topic_threshold, args.correction_threshold)
        args.audit_log.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(
            os.open(args.audit_log, flags, 0o600), "a", encoding="utf-8"
        ) as log:

            def tee(message: str) -> None:
                line = f"[{_timestamp()}] {message}"
                log.write(line + "\n")
                log.flush()
                print(line)

            tee(
                f"Starting SQLite audit for {args.bot_name!r}, state directory {str(state_dir)!r}"
            )
            databases = {name: _audit_database(state_dir / name) for name in DATABASES}
            for name, result in databases.items():
                tee(
                    f"{name} integrity={result['integrity']} journal_mode={result['journal_mode'] or '-'}"
                )
            if any(
                result["integrity"] in {"error", "failed"}
                for result in databases.values()
            ):
                tee("SQLite audit failed. See database diagnostics on stderr.")
                for name, result in databases.items():
                    if "detail" in result:
                        print(f"{name}: {result['detail']}", file=sys.stderr)
                return 1
            _write_report(
                args.rules_output,
                {
                    "bot": args.bot_name,
                    "anchor_id": args.anchor_id,
                    "updated_at": _timestamp(),
                    "source": "demo" if args.demo else "operator_jsonl",
                    "status": "review_required",
                    "total_interactions": len(events),
                    "total_corrections_tracked": sum(
                        bool(event.get("user_correction")) for event in events
                    ),
                    "rules": rules,
                    "databases": databases,
                },
            )
            tee(
                f"Saved {len(rules)} rule candidates to {str(args.rules_output)!r} for review."
            )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Correction audit failed: {exc}", file=sys.stderr)
        return 1
    return 0
