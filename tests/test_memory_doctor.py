from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from drift.core.memory_reliability import MemoryReliabilityEngine
from drift.interfaces.memory_doctor import (
    CORE_DATABASES,
    RELIABILITY_DB_NAME,
    run_memory_doctor,
)


def _create_healthy_state(state_dir: Path, chroma_dir: Path) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    chroma_dir.mkdir(parents=True, exist_ok=True)

    for db_name in CORE_DATABASES:
        if db_name == RELIABILITY_DB_NAME:
            continue
        with closing(sqlite3.connect(str(state_dir / db_name))) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS probe (id INTEGER PRIMARY KEY)")
            conn.commit()

    rel_db = state_dir / RELIABILITY_DB_NAME
    MemoryReliabilityEngine(db_path=rel_db)
    with closing(sqlite3.connect(str(rel_db))) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.commit()

    with closing(sqlite3.connect(str(chroma_dir / "chroma.sqlite3"))) as conn:
        conn.execute("CREATE TABLE collections (id TEXT PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO collections VALUES ('c1', 'drift_memory')")
        conn.commit()

    return rel_db


def test_memory_doctor_100_percent_healthy(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    chroma_dir = tmp_path / "chroma"
    rel_db = _create_healthy_state(state_dir, chroma_dir)

    report = run_memory_doctor(
        state_dir=state_dir,
        chroma_dir=chroma_dir,
        reliability_db=rel_db,
        strict=True,
    )

    assert report["healthy"] is True
    assert report["health_score"] == 100
    assert report["summary"]["failures"] == 0
    assert report["summary"]["warnings"] == 0
    assert report["summary"]["passed"] == report["summary"]["total"]


def test_memory_doctor_fix_repairs_fresh_state_to_100(tmp_path: Path) -> None:
    state_dir = tmp_path / "fresh_state"
    chroma_dir = tmp_path / "fresh_chroma"

    before = run_memory_doctor(
        state_dir=state_dir,
        chroma_dir=chroma_dir,
        strict=True,
    )
    assert before["healthy"] is False
    assert before["summary"]["warnings"] > 0

    repaired = run_memory_doctor(
        state_dir=state_dir,
        chroma_dir=chroma_dir,
        apply_fix=True,
        strict=True,
    )
    assert repaired["healthy"] is True
    assert repaired["health_score"] == 100
    assert repaired["summary"]["warnings"] == 0
    assert repaired["summary"]["failures"] == 0
    assert (state_dir / RELIABILITY_DB_NAME).is_file()
    assert any(c["name"] == f"sqlite:{RELIABILITY_DB_NAME}" for c in repaired["checks"])


def test_memory_doctor_detects_corrupt_sqlite_db(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    chroma_dir = tmp_path / "chroma"
    rel_db = _create_healthy_state(state_dir, chroma_dir)

    (state_dir / "being.db").write_bytes(b"not a valid sqlite database payload")

    report = run_memory_doctor(
        state_dir=state_dir,
        chroma_dir=chroma_dir,
        reliability_db=rel_db,
    )
    assert report["healthy"] is False
    assert report["summary"]["failures"] >= 1
    being_check = next(c for c in report["checks"] if c["name"] == "sqlite:being.db")
    assert being_check["status"] == "fail"
    assert being_check["critical"] is True


def test_memory_doctor_rejects_symlinked_database(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    chroma_dir = tmp_path / "chroma"
    rel_db = _create_healthy_state(state_dir, chroma_dir)

    outside = tmp_path / "outside.db"
    with closing(sqlite3.connect(str(outside))) as conn:
        conn.execute("CREATE TABLE t (id INTEGER)")
        conn.commit()
    (state_dir / "nexus.db").unlink()
    (state_dir / "nexus.db").symlink_to(outside)

    report = run_memory_doctor(
        state_dir=state_dir,
        chroma_dir=chroma_dir,
        reliability_db=rel_db,
    )
    assert report["healthy"] is False
    nexus_check = next(c for c in report["checks"] if c["name"] == "sqlite:nexus.db")
    assert nexus_check["status"] == "fail"


def test_memory_doctor_rejects_explicit_symlinked_reliability_db(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    chroma_dir = tmp_path / "chroma"
    _create_healthy_state(state_dir, chroma_dir)

    outside = tmp_path / "outside_rel.db"
    with closing(sqlite3.connect(str(outside))) as conn:
        conn.execute("CREATE TABLE t (id INTEGER)")
        conn.commit()
    rel_link = state_dir / RELIABILITY_DB_NAME
    rel_link.unlink()
    rel_link.symlink_to(outside)

    report = run_memory_doctor(
        state_dir=state_dir,
        chroma_dir=chroma_dir,
        reliability_db=rel_link,
        apply_fix=True,
    )
    assert report["healthy"] is False
    sqlite_rel = next(
        c for c in report["checks"] if c["name"] == f"sqlite:{RELIABILITY_DB_NAME}"
    )
    rel_health = next(c for c in report["checks"] if c["name"] == "memory_reliability")
    assert sqlite_rel["status"] == "fail"
    assert rel_health["status"] == "fail"


def test_memory_doctor_fix_preserves_and_reports_existing_reliability_rows(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    chroma_dir = tmp_path / "chroma"
    rel_db = _create_healthy_state(state_dir, chroma_dir)

    # Drop one table while keeping an unresolved contradiction in the other.
    with closing(sqlite3.connect(str(rel_db))) as conn:
        conn.execute(
            "INSERT INTO contradictions (memory_a_id, memory_b_id, contradiction_type, severity, detected_at, resolution) "
            "VALUES ('m1', 'm2', 'factual', 0.8, '2026-12-19T00:00:00', 'unresolved')"
        )
        conn.execute("DROP TABLE memory_reliability")
        conn.commit()

    report = run_memory_doctor(
        state_dir=state_dir,
        chroma_dir=chroma_dir,
        reliability_db=rel_db,
        apply_fix=True,
        strict=True,
    )
    assert report["healthy"] is False
    rel_check = next(c for c in report["checks"] if c["name"] == "memory_reliability")
    assert rel_check["status"] == "warn"
    assert rel_check["metrics"]["repaired"] is True
    assert rel_check["metrics"]["unresolved_contradictions"] == 1


def test_memory_doctor_warns_on_unresolved_contradictions(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    chroma_dir = tmp_path / "chroma"
    rel_db = _create_healthy_state(state_dir, chroma_dir)

    with closing(sqlite3.connect(str(rel_db))) as conn:
        conn.execute(
            "INSERT INTO contradictions (memory_a_id, memory_b_id, contradiction_type, severity, detected_at, resolution) "
            "VALUES ('m1', 'm2', 'factual', 0.8, '2026-12-19T00:00:00', 'unresolved')"
        )
        conn.commit()

    report = run_memory_doctor(
        state_dir=state_dir,
        chroma_dir=chroma_dir,
        reliability_db=rel_db,
        strict=True,
    )
    assert report["healthy"] is False
    rel_check = next(c for c in report["checks"] if c["name"] == "memory_reliability")
    assert rel_check["status"] == "warn"
    assert rel_check["metrics"]["unresolved_contradictions"] == 1


def test_memory_doctor_cli_json_and_fix(tmp_path: Path) -> None:
    state_dir = tmp_path / "cli_state"
    chroma_dir = tmp_path / "cli_chroma"
    repo_root = Path(__file__).resolve().parents[1]

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "drift.interfaces.cli",
            "memory",
            "doctor",
            "--state-dir",
            str(state_dir),
            "--chroma-dir",
            str(chroma_dir),
            "--fix",
            "--strict",
            "--json",
        ],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["healthy"] is True
    assert payload["health_score"] == 100
    assert payload["summary"]["warnings"] == 0
    assert payload["summary"]["failures"] == 0
    assert payload["reliability_db"].endswith(f"/{RELIABILITY_DB_NAME}")
