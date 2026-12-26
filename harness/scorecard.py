"""Prompt capture, unified pre-kill vs. post-restart diffing, and SQLite SHA-256 scorecard.

Enforces the strict verdict vocabulary at the SQLite schema level:
  CHECK (status IN ('verified', 'failed', 'blocked', 'not_run'))
so no skipped, blocked, or errored check can ever be recorded as passing.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import platform
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harness import VALID_STATUSES


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def utc_timestamp_slug() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S_%fZ")


def utc_iso() -> str:
    return datetime.now(UTC).isoformat()


def git_head_sha(repo_root: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return res.stdout.strip() if res.returncode == 0 else "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


@dataclass
class PromptCapture:
    prompt_path: Path
    prompt_sha256: str
    captured_at: str
    prompt_text: str


def save_prompt_capture(
    captures_dir: Path,
    *,
    run_id: str,
    arm: str,
    stage: str,
    prompt_text: str,
) -> PromptCapture:
    """Dump the entire assembled prompt verbatim to a timestamped log file + SHA-256."""
    captures_dir.mkdir(parents=True, exist_ok=True)
    slug = utc_timestamp_slug()
    safe_stage = "".join(c if c.isalnum() or c in "-_" else "_" for c in stage)
    filename = f"{run_id}_{arm}_{safe_stage}_{slug}.prompt.txt"
    path = captures_dir / filename
    path.write_text(prompt_text, encoding="utf-8")
    digest = sha256_text(prompt_text)
    return PromptCapture(
        prompt_path=path,
        prompt_sha256=digest,
        captured_at=utc_iso(),
        prompt_text=prompt_text,
    )


def save_prompt_diff(
    diffs_dir: Path,
    *,
    run_id: str,
    arm: str,
    label: str,
    before_capture: PromptCapture,
    after_capture: PromptCapture,
) -> tuple[Path, str]:
    """Compute and save a unified diff comparing pre-kill vs. post-restart prompt captures."""
    diffs_dir.mkdir(parents=True, exist_ok=True)
    safe_label = "".join(c if c.isalnum() or c in "-_" else "_" for c in label)
    diff_lines = list(
        difflib.unified_diff(
            before_capture.prompt_text.splitlines(keepends=True),
            after_capture.prompt_text.splitlines(keepends=True),
            fromfile=f"pre_kill/{before_capture.prompt_path.name} (sha256:{before_capture.prompt_sha256[:12]})",
            tofile=f"post_restart/{after_capture.prompt_path.name} (sha256:{after_capture.prompt_sha256[:12]})",
            n=3,
        )
    )
    diff_text = (
        "".join(diff_lines)
        if diff_lines
        else "# No textual difference between pre-kill and post-restart prompt captures.\n"
    )
    diff_path = diffs_dir / f"{run_id}_{arm}_{safe_label}.diff"
    diff_path.write_text(diff_text, encoding="utf-8")
    return diff_path, diff_text


class ScorecardDB:
    """Deterministic SQLite scorecard preserving hashes, verdicts, exit codes, and paths."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=FULL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    started_at TEXT NOT NULL,
                    fixture_path TEXT NOT NULL,
                    fixture_sha256 TEXT NOT NULL,
                    arms TEXT NOT NULL,
                    python_version TEXT NOT NULL,
                    git_commit TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    arm TEXT NOT NULL,
                    suite_rank TEXT NOT NULL,
                    suite_name TEXT NOT NULL,
                    row_name TEXT NOT NULL,
                    cell TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('verified', 'failed', 'blocked', 'not_run')),
                    recursion_cap INTEGER NOT NULL,
                    passes_executed INTEGER NOT NULL,
                    stale_absent INTEGER,
                    correction_present INTEGER,
                    uncertainty_flagged INTEGER,
                    prompt_sha256 TEXT NOT NULL,
                    prompt_path TEXT,
                    diff_path TEXT,
                    exit_code INTEGER,
                    stderr TEXT,
                    details_json TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    FOREIGN KEY (run_id) REFERENCES runs(run_id)
                )
                """
            )

    def register_run(
        self,
        *,
        run_id: str,
        fixture_path: Path,
        arms: list[str],
        repo_root: Path,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO runs (
                    run_id, started_at, fixture_path, fixture_sha256,
                    arms, python_version, git_commit
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    utc_iso(),
                    str(fixture_path),
                    sha256_file(fixture_path),
                    ",".join(arms),
                    platform.python_version(),
                    git_head_sha(repo_root),
                ),
            )

    def record_result(
        self,
        *,
        run_id: str,
        arm: str,
        suite_rank: str,
        suite_name: str,
        row_name: str,
        cell: str,
        status: str,
        recursion_cap: int,
        passes_executed: int,
        prompt_sha256: str,
        prompt_path: Path | None = None,
        diff_path: Path | None = None,
        stale_absent: bool | None = None,
        correction_present: bool | None = None,
        uncertainty_flagged: bool | None = None,
        exit_code: int | None = None,
        stderr: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        if status not in VALID_STATUSES:
            raise ValueError(
                f"Invalid status {status!r}; must be one of {VALID_STATUSES}"
            )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO results (
                    run_id, arm, suite_rank, suite_name, row_name, cell, status,
                    recursion_cap, passes_executed, stale_absent, correction_present,
                    uncertainty_flagged, prompt_sha256, prompt_path, diff_path,
                    exit_code, stderr, details_json, recorded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    arm,
                    suite_rank,
                    suite_name,
                    row_name,
                    cell,
                    status,
                    int(recursion_cap),
                    int(passes_executed),
                    None if stale_absent is None else int(bool(stale_absent)),
                    None
                    if correction_present is None
                    else int(bool(correction_present)),
                    None
                    if uncertainty_flagged is None
                    else int(bool(uncertainty_flagged)),
                    prompt_sha256,
                    str(prompt_path) if prompt_path else None,
                    str(diff_path) if diff_path else None,
                    exit_code,
                    stderr or "",
                    json.dumps(details or {}, sort_keys=True),
                    utc_iso(),
                ),
            )

    def fetch_run_results(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM results WHERE run_id = ? ORDER BY id ASC", (run_id,)
            ).fetchall()
        return [dict(r) for r in rows]
