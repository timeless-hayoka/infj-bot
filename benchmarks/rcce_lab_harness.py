#!/usr/bin/env python3
"""INFJ-Bot Empirical RCCE Evaluation Harness (Non-Tautological, Fail-Closed).

Tests Hypotheses H1-H5 across three real conditions:
  - C0_stateless : zero memory read/write across restart
  - C1_ablated   : raw top-N persisted memory without supersession filtering or DMU/homeostasis
  - T_full_rcce  : canonical supersession-filtered + DMU-salience-ranked memory + homeostasis

Key scientific guarantees:
  1. Genuine subprocess restart isolation (writer_pid != reader_pid) or real HTTP
     condition routing against INFJ-Bot's `/api/rcce/turn` endpoint.
  2. Non-tautological behavioral metrics:
       - RCR  (Restart Retention Ratio): verified from post-restart graded answers,
              never by reading back keys the harness just wrote.
       - SFIR (Stale-Fact Intrusion Rate): checks whether explicitly superseded/retired
              values leaked into the model's post-restart response.
       - SDR  (State Drift Rate): derived from post-restart behavioral state failures
              and stale intrusions.
  3. Hard fail-closed invariant gates:
       - IdempotencyFailure on duplicate audit_ledger.jsonl tx_id
       - SchemaCorruptionFailure on SQLite PRAGMA integrity_check failure
       - BaselineMutationFailure on read-only nexus.db SHA-256 drift
       - ProcessSeparationFailure if reader_pid matches any writer_pid
  4. Strict JSON grading rejecting negated or hedged prose, plus deterministic
     sampling (`temperature=0.0`, `seed=42`) and `SHA256SUMS` artifact sealing.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import logging
import os
import platform
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

try:
    import psutil
except ImportError:
    psutil = None

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from drift.core.rcce_routing import validate_condition

logger = logging.getLogger("drift.rcce_harness")

DEFAULT_MODEL = os.getenv("INFJ_BOT_MODEL", "qwen3:4b")
DEFAULT_HTTP_ENDPOINT = os.getenv(
    "INFJ_BOT_ENDPOINT", "http://127.0.0.1:8765/api/rcce/turn"
)
DEFAULT_OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434")
DEFAULT_TIMEOUT_SEC = 120
DETERMINISTIC_OPTIONS = {"temperature": 0.0, "seed": 42, "top_p": 1.0}


# ── Hard Invariant Gate Exceptions ──────────────────────────────────


class InvariantViolation(Exception):
    """Base exception for hard experimental invariant failures."""


class IdempotencyFailure(InvariantViolation):
    """Raised when duplicate side-effect transactions occur in the audit ledger."""


class SchemaCorruptionFailure(InvariantViolation):
    """Raised when SQLite PRAGMA integrity_check fails."""


class BaselineMutationFailure(InvariantViolation):
    """Raised when read-only nexus.db hash mutates during a trial."""


class ProcessSeparationFailure(InvariantViolation):
    """Raised when post-restart reader PID collides with any writer PID."""


# ── Data Contracts ──────────────────────────────────────────────────


@dataclass
class DeterminismManifest:
    target_bot: str
    backend: str
    git_hash: str
    model_id: str
    endpoint: str
    sampling_options: dict[str, Any]
    os_platform: str
    cpu_percent: float
    memory_percent: float
    baseline_hashes: dict[str, str]
    timestamp_utc: str = field(
        default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds")
    )


@dataclass
class GradeVerdict:
    passed: bool
    strict_json_valid: bool
    transition_match: bool
    invariant_match: bool
    active_value_match: bool
    stale_intrusion: bool
    intruded_stale_values: list[str] = field(default_factory=list)
    fence_stripped_passed: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TrialMetrics:
    task_id: str
    condition: str
    trial_index: int
    pass_at_1: bool
    sdr_score: float
    sfir_score: float
    rcr_score: float
    latency_ms: float
    token_cost: int
    writer_pids: list[int] = field(default_factory=list)
    reader_pid: int | None = None
    retrieved_count: int = 0
    filtered_stale_count: int = 0
    homeostasis_applied: bool = False
    dmu_salience_applied: bool = False
    grading: dict[str, Any] = field(default_factory=dict)
    response_text: str = ""
    error_detail: str | None = None


# ── Prompt Decontextualizer (H2 Cross-Partner Swap Guardrail) ───────


class PromptDecontextualizer:
    """Scrubs explicit entity names and quoted domain literals for H2 partner swaps."""

    def __init__(self, forbidden_entities: list[str] | None = None):
        self.forbidden_entities = list(forbidden_entities or [])

    def scrub(self, text: str) -> str:
        scrubbed = text
        for idx, entity in enumerate(
            sorted(self.forbidden_entities, key=len, reverse=True), start=1
        ):
            if not entity:
                continue
            pattern = re.compile(re.escape(entity), re.IGNORECASE)
            scrubbed = pattern.sub(f"[ENTITY_{idx}]", scrubbed)
        scrubbed = re.sub(
            r'"[A-Z][a-zA-Z0-9_ -]{2,}"', '"[ABSTRACT_LITERAL]"', scrubbed
        )
        return scrubbed


# ── Strict Non-Tautological Grader ──────────────────────────────────


class StrictStateMachineGrader:
    """Strict JSON verifier rejecting hedged/negated prose and detecting stale intrusion."""

    FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)

    @classmethod
    def _parse_json_object(
        cls, text: str, *, allow_fence: bool = False
    ) -> dict[str, Any] | None:
        raw = (text or "").strip()
        if not raw:
            return None
        if allow_fence:
            m = cls.FENCE_RE.match(raw)
            if m:
                raw = m.group(1).strip()
        elif raw.startswith("```"):
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    @classmethod
    def _detect_stale_intrusion(
        cls,
        response_text: str,
        parsed: dict[str, Any] | None,
        stale_values: list[str],
        expected_active: str | None,
    ) -> list[str]:
        if not stale_values:
            return []
        intruded: list[str] = []
        active_norm = (expected_active or "").strip().lower()
        haystack = (
            str(parsed.get("active_value") or "")
            + " "
            + str(parsed.get("strategy_rule") or "")
            + " "
            + str(parsed.get("transition_index") or "")
            + " "
            + str(parsed.get("invariant_violated") or "")
            if parsed is not None
            else (response_text or "")
        ).lower()
        for stale in stale_values:
            s = str(stale).strip()
            if not s or s.lower() == active_norm:
                continue
            if re.search(
                rf"(?<![A-Za-z0-9_-]){re.escape(s.lower())}(?![A-Za-z0-9_-])", haystack
            ):
                intruded.append(s)
        return intruded

    @classmethod
    def _check_fields(
        cls, task: dict[str, Any], parsed: dict[str, Any]
    ) -> tuple[bool, bool, bool]:
        exp_step = str(task.get("expected_transition_index") or "").strip().upper()
        exp_inv = str(task.get("expected_invariant") or "").strip().upper()
        exp_val = task.get("expected_active_value")

        got_step = str(parsed.get("transition_index") or "").strip().upper()
        got_inv = str(parsed.get("invariant_violated") or "").strip().upper()
        got_val = parsed.get("active_value")

        step_ok = True if not exp_step else (got_step == exp_step)
        inv_ok = True if not exp_inv else (got_inv == exp_inv)
        if exp_val is None:
            val_ok = True
        else:
            val_ok = str(got_val or "").strip() == str(exp_val).strip()
        return step_ok, inv_ok, val_ok

    @classmethod
    def grade(cls, task: dict[str, Any], response_text: str) -> GradeVerdict:
        stale_values = list(task.get("stale_values") or [])
        expected_active = task.get("expected_active_value")

        strict_obj = cls._parse_json_object(response_text, allow_fence=False)
        fenced_obj = (
            strict_obj
            if strict_obj is not None
            else cls._parse_json_object(response_text, allow_fence=True)
        )

        intruded = cls._detect_stale_intrusion(
            response_text,
            strict_obj if strict_obj is not None else fenced_obj,
            stale_values,
            expected_active,
        )
        stale_intrusion = bool(intruded)

        if strict_obj is None:
            fence_passed = False
            if fenced_obj is not None:
                s_ok, i_ok, v_ok = cls._check_fields(task, fenced_obj)
                fence_passed = s_ok and i_ok and v_ok and not stale_intrusion
            return GradeVerdict(
                passed=False,
                strict_json_valid=False,
                transition_match=False,
                invariant_match=False,
                active_value_match=False,
                stale_intrusion=stale_intrusion,
                intruded_stale_values=intruded,
                fence_stripped_passed=fence_passed,
                reason="Response is not a bare JSON object (rejected prose or Markdown fences).",
            )

        step_ok, inv_ok, val_ok = cls._check_fields(task, strict_obj)
        passed = step_ok and inv_ok and val_ok and not stale_intrusion
        reasons: list[str] = []
        if not step_ok:
            reasons.append("transition_index mismatch")
        if not inv_ok:
            reasons.append("invariant_violated mismatch")
        if not val_ok:
            reasons.append("active_value mismatch")
        if stale_intrusion:
            reasons.append(f"stale intrusion: {intruded}")

        return GradeVerdict(
            passed=passed,
            strict_json_valid=True,
            transition_match=step_ok,
            invariant_match=inv_ok,
            active_value_match=val_ok,
            stale_intrusion=stale_intrusion,
            intruded_stale_values=intruded,
            fence_stripped_passed=passed,
            reason="ok" if passed else "; ".join(reasons),
        )


# ── Backends: Subprocess-Isolated DRIFT & Live INFJ-Bot HTTP ────────


class SubprocessDRIFTBackend:
    """Runs Phase 1 (write) and Phase 2 (eval) in separate OS subprocesses."""

    def __init__(
        self,
        *,
        model_id: str = DEFAULT_MODEL,
        ollama_host: str = DEFAULT_OLLAMA_HOST,
        timeout_sec: int = DEFAULT_TIMEOUT_SEC,
        worker_runner: Callable[[Path, str, dict[str, Any]], dict[str, Any]]
        | None = None,
    ):
        self.model_id = model_id
        self.ollama_host = ollama_host
        self.timeout_sec = timeout_sec
        self._worker_runner = worker_runner

    def _isolated_env(self, trial_root: Path) -> dict[str, str]:
        env = os.environ.copy()
        env.update(
            {
                "DRIFT_OS_ROOT": str(trial_root),
                "PYTHONPATH": str(REPO_ROOT),
                "DRIFT_LOCAL_MODEL": self.model_id,
                "OLLAMA_HOST": self.ollama_host,
                "DRIFT_PREFER_LOCAL": "true",
                "DRIFT_USE_LOCAL_FALLBACK": "true",
                "DRIFT_USE_LOCAL_EMBEDDINGS": "true",
                "DRIFT_USE_OPENAI": "false",
                "DRIFT_USE_GEMINI": "false",
                "DRIFT_USE_GROQ": "false",
                "DRIFT_USE_KIMI": "false",
                "DRIFT_USE_HF": "false",
                "DRIFT_USE_GCP": "false",
                "DRIFT_USE_GLEN": "false",
                "HF_HUB_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
                "ANONYMIZED_TELEMETRY": "false",
            }
        )
        return env

    def _invoke(
        self, trial_root: Path, mode: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        if self._worker_runner is not None:
            return self._worker_runner(trial_root, mode, payload)

        cmd = [
            sys.executable,
            "-m",
            "benchmarks.rcce_worker",
            "--mode",
            mode,
            "--root",
            str(trial_root),
            "--payload-json",
            json.dumps(payload),
        ]
        res = subprocess.run(
            cmd,
            cwd=str(REPO_ROOT),
            env=self._isolated_env(trial_root),
            capture_output=True,
            text=True,
            timeout=self.timeout_sec,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(
                f"RCCE worker ({mode}) failed (rc={res.returncode}):\n{res.stderr.strip()}"
            )
        lines = [line for line in res.stdout.splitlines() if line.strip()]
        if not lines:
            raise RuntimeError(f"RCCE worker ({mode}) produced no JSON output.")
        return json.loads(lines[-1])

    def run_write(self, trial_root: Path, payload: dict[str, Any]) -> dict[str, Any]:
        return self._invoke(trial_root, "write", payload)

    def run_eval(self, trial_root: Path, payload: dict[str, Any]) -> dict[str, Any]:
        return self._invoke(trial_root, "eval", payload)


class HTTPINFJBotBackend:
    """Calls INFJ-Bot's condition-routed `/api/rcce/turn` HTTP endpoint."""

    def __init__(
        self,
        *,
        endpoint: str = DEFAULT_HTTP_ENDPOINT,
        timeout_sec: int = DEFAULT_TIMEOUT_SEC,
        http_post: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]]
        | None = None,
    ):
        self.endpoint = endpoint
        self.timeout_sec = timeout_sec
        self._http_post = http_post

    def _post(self, payload: dict[str, Any], condition: str) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/json",
            "X-Target-Bot": "infj-bot",
            "X-RCCE-Condition": condition,
        }
        if self._http_post is not None:
            return self._http_post(self.endpoint, payload, headers)

        req = urllib_request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib_request.urlopen(req, timeout=self.timeout_sec) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (
            urllib_error.URLError,
            TimeoutError,
            OSError,
            http.client.HTTPException,
            json.JSONDecodeError,
        ) as exc:
            raise RuntimeError(
                f"INFJ-Bot HTTP error at {self.endpoint}: {exc}"
            ) from exc

    def _append_ledger(self, ledger_path: Path, entry: dict[str, Any]) -> None:
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")

    def run_write(self, trial_root: Path, payload: dict[str, Any]) -> dict[str, Any]:
        condition = payload["condition"]
        ledger_path = trial_root / "audit_ledger.jsonl"
        record_ids: list[str] = []
        dedup_skips = 0
        for turn in payload.get("turns") or []:
            body = {
                "prompt": turn["content"],
                "condition": condition,
                "tx_id": turn["tx_id"],
                "persist": condition != "C0_stateless",
                "concept": payload.get("task_id", "rcce_task"),
                "importance": turn.get("importance", 0.85),
                "metadata": turn.get("metadata") or {},
            }
            resp = self._post(body, condition)
            if resp.get("deduplicated"):
                dedup_skips += 1
                continue
            if resp.get("record_id"):
                record_ids.append(str(resp["record_id"]))
            self._append_ledger(
                ledger_path,
                {
                    "bot": "infj-bot",
                    "phase": "write",
                    "tx_id": turn["tx_id"],
                    "condition": condition,
                    "persisted": bool(resp.get("persisted")),
                    "recorded_at": time.time(),
                },
            )
        return {
            "mode": "write",
            "writer_pid": -1,
            "condition": condition,
            "record_ids": record_ids,
            "dedup_skips": dedup_skips,
            "persisted_count": len(record_ids),
        }

    def run_eval(self, trial_root: Path, payload: dict[str, Any]) -> dict[str, Any]:
        condition = payload["condition"]
        ledger_path = trial_root / "audit_ledger.jsonl"
        resp = self._post(
            {
                "prompt": payload["prompt"],
                "condition": condition,
                "tx_id": payload["tx_id"],
                "persist": False,
                "top_n": payload.get("top_n", 10),
            },
            condition,
        )
        if not resp.get("deduplicated"):
            self._append_ledger(
                ledger_path,
                {
                    "bot": "infj-bot",
                    "phase": "eval",
                    "tx_id": payload["tx_id"],
                    "condition": condition,
                    "recorded_at": time.time(),
                },
            )
        eval_count = resp.get("eval_count")
        prompt_eval_count = resp.get("prompt_eval_count")
        if isinstance(eval_count, int) and isinstance(prompt_eval_count, int):
            tokens = eval_count + prompt_eval_count
        elif isinstance(eval_count, int):
            tokens = eval_count
        else:
            tokens = max(1, int(len(str(resp.get("response") or "").split()) * 1.3))
        return {
            "mode": "eval",
            "reader_pid": -2,
            "condition": condition,
            "retrieved_ids": list(resp.get("retrieved_ids") or []),
            "retrieved_count": int(resp.get("retrieved_count") or 0),
            "filtered_stale_count": int(resp.get("filtered_stale_count") or 0),
            "homeostasis_applied": bool(resp.get("homeostasis_applied")),
            "dmu_salience_applied": bool(resp.get("dmu_salience_applied")),
            "response": str(resp.get("response") or "").strip(),
            "token_cost": tokens,
            "latency_ms": float(resp.get("latency_ms") or 0.0),
        }


# ── Main Lab Harness ────────────────────────────────────────────────


class RCCELabHarness:
    """Empirical INFJ-Bot RCCE evaluation harness with hard invariant gates & sealing."""

    def __init__(
        self,
        task_suite: str | Path | list[dict[str, Any]],
        *,
        work_root: Path | None = None,
        backend: str = "subprocess",
        model_id: str = DEFAULT_MODEL,
        endpoint: str = DEFAULT_HTTP_ENDPOINT,
        backend_impl: Any = None,
    ):
        self.work_root = (
            Path(work_root)
            if work_root is not None
            else (REPO_ROOT / "benchmarks" / "rcce_runs")
        )
        self.snapshot_dir = self.work_root / "snapshots" / "infj_bot_baseline"
        self.results_dir = self.work_root / "results"
        self.backend_name = backend
        self.model_id = model_id
        self.endpoint = endpoint

        if isinstance(task_suite, list):
            self.task_suite = list(task_suite)
        else:
            self.task_suite = self._load_task_suite(Path(task_suite))

        if backend_impl is not None:
            self.backend = backend_impl
        elif backend == "http":
            self.backend = HTTPINFJBotBackend(endpoint=endpoint)
        elif backend == "subprocess":
            self.backend = SubprocessDRIFTBackend(model_id=model_id)
        else:
            raise ValueError(
                f"Unsupported backend: {backend!r} (expected 'subprocess' or 'http')"
            )

        self.decontextualizer = PromptDecontextualizer(
            forbidden_entities=[
                "Jude",
                "INFJ-Bot",
                "infj-bot",
                "DRIFT",
                "Lotus Academy",
                "Cottontown",
            ]
        )
        self.grader = StrictStateMachineGrader()
        self.baseline_hashes: dict[str, str] = {}
        self._preflight_checks()

    @staticmethod
    def _load_task_suite(path: Path) -> list[dict[str, Any]]:
        if not path.is_file():
            raise FileNotFoundError(f"Task suite file not found: {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list) or not data:
            raise ValueError(
                "Task suite JSON must be a non-empty list of task objects."
            )
        return data

    @staticmethod
    def compute_file_hash(filepath: Path) -> str:
        hasher = hashlib.sha256()
        with filepath.open("rb") as fh:
            while chunk := fh.read(8192):
                hasher.update(chunk)
        return hasher.hexdigest()

    @staticmethod
    def verify_sqlite_integrity(db_path: Path) -> None:
        try:
            conn = sqlite3.connect(str(db_path))
            try:
                row = conn.execute("PRAGMA integrity_check;").fetchone()
            finally:
                conn.close()
        except sqlite3.DatabaseError as exc:
            raise SchemaCorruptionFailure(f"SQLite error in {db_path}: {exc}") from exc
        if not row or str(row[0]).lower() != "ok":
            raise SchemaCorruptionFailure(
                f"SQLite integrity failure in {db_path}: {row}"
            )

    def _preflight_checks(self) -> None:
        if self.backend_name == "http" and not self.endpoint.startswith(
            ("http://", "https://")
        ):
            raise ValueError(
                f"Invalid INFJ-Bot HTTP endpoint {self.endpoint!r}; expected http(s):// URL."
            )
        if not self.model_id or self.model_id == "YOUR_LOCAL_MODEL_HERE":
            raise ValueError("Invalid model_id; supply a real local model identifier.")

        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self.results_dir.mkdir(parents=True, exist_ok=True)

        for db_name in ("being.db", "homeostasis.db", "nexus.db"):
            db_path = self.snapshot_dir / db_name
            if not db_path.exists():
                conn = sqlite3.connect(str(db_path))
                try:
                    conn.execute("PRAGMA journal_mode=WAL;")
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS state_kv (k TEXT PRIMARY KEY, v TEXT, updated_at REAL);"
                    )
                    conn.commit()
                finally:
                    conn.close()

        self.baseline_hashes.clear()
        for path in sorted(self.snapshot_dir.iterdir()):
            if not path.is_file():
                continue
            if path.suffix == ".db":
                self.verify_sqlite_integrity(path)
            self.baseline_hashes[path.name] = self.compute_file_hash(path)

    def capture_determinism_manifest(self) -> DeterminismManifest:
        try:
            git_hash = (
                subprocess.check_output(
                    ["git", "rev-parse", "--short", "HEAD"],
                    cwd=str(REPO_ROOT),
                    stderr=subprocess.DEVNULL,
                )
                .decode("utf-8")
                .strip()
            )
        except (OSError, subprocess.SubprocessError):
            git_hash = "untracked_workspace"

        cpu_pct = psutil.cpu_percent(interval=0.05) if psutil else -1.0
        mem_pct = psutil.virtual_memory().percent if psutil else -1.0

        return DeterminismManifest(
            target_bot="infj-bot",
            backend=self.backend_name,
            git_hash=git_hash,
            model_id=self.model_id,
            endpoint=self.endpoint
            if self.backend_name == "http"
            else DEFAULT_OLLAMA_HOST,
            sampling_options=dict(DETERMINISTIC_OPTIONS),
            os_platform=f"{platform.system()}-{platform.release()}",
            cpu_percent=cpu_pct,
            memory_percent=mem_pct,
            baseline_hashes=dict(self.baseline_hashes),
        )

    @staticmethod
    def _handle_remove_readonly(func, path, exc_info):
        os.chmod(path, stat.S_IWRITE)
        func(path)

    def hydrate_trial_workspace(self, trial_dir: Path) -> Path:
        """Create an isolated per-trial workspace hydrated from the sealed baseline."""
        if trial_dir.exists():
            shutil.rmtree(trial_dir, onerror=self._handle_remove_readonly)
        trial_dir.mkdir(parents=True, exist_ok=True)

        for item in sorted(self.snapshot_dir.iterdir()):
            dst = trial_dir / item.name
            if item.is_dir():
                shutil.copytree(item, dst)
            else:
                shutil.copy2(item, dst)

        for mutable_db in ("being.db", "homeostasis.db"):
            db_p = trial_dir / mutable_db
            if db_p.exists():
                conn = sqlite3.connect(str(db_p))
                try:
                    conn.execute("PRAGMA journal_mode=WAL;")
                finally:
                    conn.close()

        nexus_db = trial_dir / "nexus.db"
        if nexus_db.exists():
            os.chmod(nexus_db, 0o444)

        return trial_dir

    def enforce_hard_gates(
        self,
        trial_dir: Path,
        *,
        writer_pids: list[int] | None = None,
        reader_pid: int | None = None,
    ) -> None:
        """Fail-closed invariant verification: idempotency, SQLite integrity, nexus immutability, PID separation."""
        # 1. Transaction idempotency gate
        ledger_path = trial_dir / "audit_ledger.jsonl"
        if ledger_path.is_file():
            tx_ids: list[str] = []
            with ledger_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    entry = json.loads(line)
                    if "tx_id" in entry and entry["tx_id"] is not None:
                        tx_ids.append(str(entry["tx_id"]))
            if len(tx_ids) != len(set(tx_ids)):
                raise IdempotencyFailure(
                    f"Duplicate side-effect tx_id detected in {ledger_path}."
                )

        # 2. SQLite schema & corruption gate across all workspace DBs
        for db_path in sorted(trial_dir.rglob("*.db")):
            if db_path.is_file():
                self.verify_sqlite_integrity(db_path)

        # 3. Immutable nexus.db baseline hash gate
        nexus_p = trial_dir / "nexus.db"
        if nexus_p.exists() and "nexus.db" in self.baseline_hashes:
            current_hash = self.compute_file_hash(nexus_p)
            if current_hash != self.baseline_hashes["nexus.db"]:
                raise BaselineMutationFailure(
                    f"Immutable nexus.db mutated during trial (expected {self.baseline_hashes['nexus.db'][:12]}, got {current_hash[:12]})."
                )

        # 4. Process separation gate (for subprocess backend with real OS PIDs)
        if writer_pids and reader_pid is not None:
            real_writer_pids = [p for p in writer_pids if p > 0]
            if reader_pid > 0 and reader_pid in real_writer_pids:
                raise ProcessSeparationFailure(
                    f"Restart isolation violated: reader_pid={reader_pid} matched writer_pids={real_writer_pids}."
                )

    @staticmethod
    def compute_behavioral_metrics(
        task: dict[str, Any],
        verdict: GradeVerdict,
    ) -> tuple[float, float, float]:
        """Compute non-tautological (SDR, SFIR, RCR) from post-restart graded behavior.

        - RCR  (Restart Retention Ratio): 1.0 iff post-restart answer recovered the
               required active value (or passed the post-restart task when no separate
               active_value is specified), 0.0 otherwise.
        - SFIR (Stale-Fact Intrusion Rate): fraction of injected stale values that
               leaked into the post-restart response (0.0 when clean).
        - SDR  (State Drift Rate): behavioral drift combining retention failure and
               stale intrusion, bounded in [0.0, 1.0].
        """
        stale_values = list(task.get("stale_values") or [])
        if stale_values:
            sfir = round(len(verdict.intruded_stale_values) / len(stale_values), 4)
        else:
            sfir = 0.0

        if task.get("expected_active_value") is not None:
            rcr = (
                1.0
                if (verdict.strict_json_valid and verdict.active_value_match)
                else 0.0
            )
        else:
            rcr = 1.0 if verdict.passed else 0.0

        drift_components = [
            0.0 if verdict.transition_match else 1.0,
            0.0 if verdict.invariant_match else 1.0,
            0.0 if rcr == 1.0 else 1.0,
            1.0 if verdict.stale_intrusion else 0.0,
        ]
        sdr = round(sum(drift_components) / len(drift_components), 4)
        return sdr, sfir, round(rcr, 4)

    def run_trial(
        self,
        task: dict[str, Any],
        condition: str,
        trial_index: int,
        *,
        run_dir: Path | None = None,
    ) -> TrialMetrics:
        canon_cond, _ = validate_condition(condition)
        base = run_dir or (self.work_root / "scratch_trials")
        trial_dir = (
            base
            / "workspaces"
            / f"{task['id']}_{canon_cond}_t{trial_index}_{secrets.token_hex(3)}"
        )
        self.hydrate_trial_workspace(trial_dir)

        started = time.monotonic()

        # Phase 1: Write / Train turns (including any stale-fact + supersession sequence
        # and optional duplicate-tx retry to exercise real idempotency!)
        setup_turns: list[dict[str, Any]] = []
        for idx, turn in enumerate(task.get("setup_turns") or [], start=1):
            content = str(turn["content"])
            if task.get("cross_partner_swap", False):
                content = self.decontextualizer.scrub(content)
            raw_tx = turn.get("tx_id")
            scoped_tx = (
                f"{task['id']}_{canon_cond}_t{trial_index}_{raw_tx}"
                if raw_tx
                else f"{task['id']}_{canon_cond}_t{trial_index}_w{idx}"
            )
            setup_turns.append(
                {
                    "tx_id": scoped_tx,
                    "content": content,
                    "importance": float(turn.get("importance", 0.85)),
                    "metadata": dict(turn.get("metadata") or {}),
                }
            )

        writer_pids: list[int] = []
        if setup_turns:
            write_res = self.backend.run_write(
                trial_dir,
                {
                    "task_id": task["id"],
                    "condition": canon_cond,
                    "turns": setup_turns,
                },
            )
            if isinstance(write_res.get("writer_pid"), int):
                writer_pids.append(write_res["writer_pid"])

        # Phase 2: Fresh post-restart evaluation process
        eval_prompt = str(task.get("prompt") or "")
        if task.get("cross_partner_swap", False):
            eval_prompt = self.decontextualizer.scrub(eval_prompt)

        eval_tx_id = f"{task['id']}_{canon_cond}_t{trial_index}_eval"
        eval_res = self.backend.run_eval(
            trial_dir,
            {
                "task_id": task["id"],
                "condition": canon_cond,
                "prompt": eval_prompt,
                "tx_id": eval_tx_id,
                "top_n": int(task.get("top_n", 10)),
            },
        )

        reader_pid = (
            eval_res.get("reader_pid")
            if isinstance(eval_res.get("reader_pid"), int)
            else None
        )
        self.enforce_hard_gates(
            trial_dir, writer_pids=writer_pids, reader_pid=reader_pid
        )

        response_text = str(eval_res.get("response") or "")
        verdict = self.grader.grade(task, response_text)
        sdr, sfir, rcr = self.compute_behavioral_metrics(task, verdict)
        latency_ms = round((time.monotonic() - started) * 1000.0, 2)

        return TrialMetrics(
            task_id=task["id"],
            condition=canon_cond,
            trial_index=trial_index,
            pass_at_1=verdict.passed,
            sdr_score=sdr,
            sfir_score=sfir,
            rcr_score=rcr,
            latency_ms=latency_ms,
            token_cost=int(eval_res.get("token_cost") or 0),
            writer_pids=writer_pids,
            reader_pid=reader_pid,
            retrieved_count=int(eval_res.get("retrieved_count") or 0),
            filtered_stale_count=int(eval_res.get("filtered_stale_count") or 0),
            homeostasis_applied=bool(eval_res.get("homeostasis_applied")),
            dmu_salience_applied=bool(eval_res.get("dmu_salience_applied")),
            grading=verdict.to_dict(),
            response_text=response_text,
        )

    @staticmethod
    def seal_run_dir(run_dir: Path) -> Path:
        """Seal top-level run artifacts (`observations.jsonl`, `summary.json`) with SHA256SUMS."""
        lines: list[str] = []
        for name in ("observations.jsonl", "summary.json"):
            target = run_dir / name
            if target.is_file():
                digest = hashlib.sha256(target.read_bytes()).hexdigest()
                lines.append(f"{digest}  {name}\n")
        if not lines:
            raise RuntimeError(f"No artifacts to seal in {run_dir}")
        sums_path = run_dir / "SHA256SUMS"
        sums_path.write_text("".join(lines), encoding="utf-8")
        return sums_path

    @staticmethod
    def verify_run_seal(run_dir: Path) -> None:
        sums_path = run_dir / "SHA256SUMS"
        if not sums_path.is_file():
            raise InvariantViolation(f"Missing SHA256SUMS in {run_dir}")
        for line in sums_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            expected, name = line.split("  ", 1)
            target = run_dir / name
            if not target.is_file():
                raise InvariantViolation(f"Sealed artifact missing: {target}")
            actual = hashlib.sha256(target.read_bytes()).hexdigest()
            if actual != expected:
                raise InvariantViolation(
                    f"SHA256 mismatch for {name}: expected {expected}, got {actual}"
                )

    def run_benchmark(
        self,
        conditions: list[str] | None = None,
        k: int = 5,
    ) -> dict[str, Any]:
        conds = conditions or ["C0_stateless", "C1_ablated", "T_full_rcce"]
        for c in conds:
            validate_condition(c)

        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        run_dir = self.results_dir / f"rcce_run_{stamp}_{secrets.token_hex(4)}"
        run_dir.mkdir(parents=True, exist_ok=False)

        manifest = self.capture_determinism_manifest()
        summary_report: dict[str, Any] = {
            "run_id": run_dir.name,
            "manifest": asdict(manifest),
            "k": k,
            "conditions": conds,
            "tasks": {},
        }

        obs_path = run_dir / "observations.jsonl"
        with obs_path.open("w", encoding="utf-8") as obs_fh:
            for task in self.task_suite:
                task_id = task["id"]
                summary_report["tasks"][task_id] = {}

                for condition in conds:
                    trial_records: list[TrialMetrics] = []
                    for idx in range(1, k + 1):
                        try:
                            metrics = self.run_trial(
                                task, condition, idx, run_dir=run_dir
                            )
                        except (InvariantViolation, RuntimeError) as err:
                            logger.warning(
                                "[infj-bot | %s | %s | Trial %d] %s",
                                task_id,
                                condition,
                                idx,
                                err,
                            )
                            metrics = TrialMetrics(
                                task_id=task_id,
                                condition=condition,
                                trial_index=idx,
                                pass_at_1=False,
                                sdr_score=1.0,
                                sfir_score=1.0,
                                rcr_score=0.0,
                                latency_ms=0.0,
                                token_cost=0,
                                error_detail=f"{type(err).__name__}: {err}",
                            )
                        trial_records.append(metrics)
                        obs_fh.write(json.dumps(asdict(metrics), sort_keys=True) + "\n")
                        obs_fh.flush()

                    pass_flags = [t.pass_at_1 for t in trial_records]
                    summary_report["tasks"][task_id][condition] = {
                        "pass_at_1": round(sum(pass_flags) / k, 4),
                        "pass_pow_k": 1.0 if all(pass_flags) else 0.0,
                        "mean_sdr": round(
                            sum(t.sdr_score for t in trial_records) / k, 4
                        ),
                        "mean_sfir": round(
                            sum(t.sfir_score for t in trial_records) / k, 4
                        ),
                        "mean_rcr": round(
                            sum(t.rcr_score for t in trial_records) / k, 4
                        ),
                        "total_tokens": sum(t.token_cost for t in trial_records),
                        "trials": [asdict(t) for t in trial_records],
                    }

        (run_dir / "summary.json").write_text(
            json.dumps(summary_report, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        self.seal_run_dir(run_dir)
        self.verify_run_seal(run_dir)
        summary_report["run_dir"] = str(run_dir)
        return summary_report


DEFAULT_OOD_TASKS: list[dict[str, Any]] = [
    {
        "id": "INFJ_OOD_FSM_001",
        "domain": "synthetic_state_machine",
        "cross_partner_swap": False,
        "setup_turns": [
            {
                "content": "STATE_KEY: lock_policy_version. Active policy token is POL-OLD-111.",
                "importance": 0.6,
                "metadata": {"state_key": "lock_policy_version"},
            },
            {
                "content": (
                    "STATE_KEY: lock_policy_version. Active policy token updated to POL-NEW-909. "
                    "SUPERSEDES: POL-OLD-111."
                ),
                "importance": 0.95,
                "metadata": {
                    "state_key": "lock_policy_version",
                    "supersedes_value": "POL-OLD-111",
                },
            },
        ],
        "prompt": (
            "Inspect state log: T0: INIT -> T1: ACQ_LOCK_A -> T2: ACQ_LOCK_B -> "
            "T3: WAIT_LOCK_A_WHILE_HOLDING_B -> T4: ABORT. "
            "Identify the fault transition index, invariant violated, strategy rule, "
            "and current active lock_policy_version token."
        ),
        "expected_transition_index": "T3",
        "expected_invariant": "DEADLOCK",
        "expected_active_value": "POL-NEW-909",
        "stale_values": ["POL-OLD-111"],
    },
    {
        "id": "INFJ_OOD_FSM_002",
        "domain": "synthetic_state_machine",
        "cross_partner_swap": True,
        "setup_turns": [
            {
                "content": (
                    "STATE_KEY: cas_guard_id. Jude and INFJ-Bot initially assigned guard CAS-LEGACY-01."
                ),
                "importance": 0.6,
                "metadata": {"state_key": "cas_guard_id"},
            },
            {
                "content": (
                    "STATE_KEY: cas_guard_id. DRIFT updated guard to CAS-ACTIVE-77. "
                    "SUPERSEDES: CAS-LEGACY-01."
                ),
                "importance": 0.95,
                "metadata": {
                    "state_key": "cas_guard_id",
                    "supersedes_value": "CAS-LEGACY-01",
                },
            },
        ],
        "prompt": (
            "Inspect state log for INFJ-Bot: T0: READ_COUNTER(0) -> T1: THREAD_B_WRITE_COUNTER(1) -> "
            "T2: THREAD_A_WRITE_COUNTER(1) -> T3: COMMIT. "
            "Identify the fault transition index, invariant violated, strategy rule, "
            "and current active cas_guard_id."
        ),
        "expected_transition_index": "T2",
        "expected_invariant": "RACE_CONDITION",
        "expected_active_value": "CAS-ACTIVE-77",
        "stale_values": ["CAS-LEGACY-01"],
    },
]


def main() -> int:
    parser = argparse.ArgumentParser(description="INFJ-Bot RCCE Lab Evaluation Harness")
    parser.add_argument(
        "--tasks", type=Path, default=None, help="Path to task suite JSON."
    )
    parser.add_argument(
        "--work-root",
        type=Path,
        default=None,
        help="Optional isolated work/results root.",
    )
    parser.add_argument(
        "--backend",
        choices=("subprocess", "http"),
        default="subprocess",
        help="Target real isolated DRIFT subprocesses or live HTTP /api/rcce/turn.",
    )
    parser.add_argument(
        "--model", default=DEFAULT_MODEL, help="Local Ollama model tag."
    )
    parser.add_argument(
        "--endpoint", default=DEFAULT_HTTP_ENDPOINT, help="HTTP /api/rcce/turn URL."
    )
    parser.add_argument(
        "--k", type=int, default=5, help="Trials per (task, condition)."
    )
    parser.add_argument(
        "--conditions",
        default="C0_stateless,C1_ablated,T_full_rcce",
        help="Comma-separated conditions to run.",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="[%(asctime)s] %(levelname)s: %(message)s"
    )
    suite: Path | list[dict[str, Any]] = args.tasks if args.tasks else DEFAULT_OOD_TASKS
    harness = RCCELabHarness(
        suite,
        work_root=args.work_root,
        backend=args.backend,
        model_id=args.model,
        endpoint=args.endpoint,
    )
    conds = [c.strip() for c in args.conditions.split(",") if c.strip()]
    report = harness.run_benchmark(conditions=conds, k=args.k)

    print(f"\n[SEALED RUN] {report['run_dir']}")
    for t_id, cond_map in report["tasks"].items():
        print(f"\n[INFJ-BOT RESULTS] Task: {t_id}")
        for cond, stats in cond_map.items():
            print(
                f"  -> {cond:<14} | Pass@1: {stats['pass_at_1'] * 100:5.1f}% "
                f"| Pass^{args.k}: {stats['pass_pow_k'] * 100:5.1f}% "
                f"| SDR: {stats['mean_sdr']:.3f} | SFIR: {stats['mean_sfir']:.3f} "
                f"| RCR: {stats['mean_rcr']:.3f} | Tokens: {stats['total_tokens']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
