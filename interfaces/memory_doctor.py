"""Memory Doctor — diagnostics and safe repair for INFJ-Bot / DRIFT memory stores.

Inspects:
  1. State directory existence, writability, and permissions.
  2. Core SQLite databases (being.db, homeostasis.db, nexus.db, memory_reliability.db):
     PRAGMA integrity_check and WAL journal mode.
  3. ChromaDB persistence store health (directory, chroma.sqlite3 integrity, import check).
  4. Memory reliability telemetry (tracked memories, projection flags, unresolved contradictions).
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import stat
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

RELIABILITY_DB_NAME = "reliability.db"
CORE_DATABASES = (
    "being.db",
    "homeostasis.db",
    "nexus.db",
    RELIABILITY_DB_NAME,
)


def configure_parser(parser) -> None:
    """Register CLI flags for `drift memory doctor`."""
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="Directory containing INFJ-Bot SQLite state databases.",
    )
    parser.add_argument(
        "--chroma-dir",
        type=Path,
        default=None,
        help="Directory containing the ChromaDB persistence store.",
    )
    parser.add_argument(
        "--reliability-db",
        type=Path,
        default=None,
        help="Path to reliability.db (defaults to <state-dir>/reliability.db).",
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help="Apply safe, non-destructive repairs (create missing dirs, enable SQLite WAL mode).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Return a non-zero exit code if any warning is present.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )


def _check_result(
    name: str,
    status: str,
    detail: str,
    *,
    critical: bool = False,
    fix_hint: str | None = None,
    metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "status": status,
        "ok": status == "pass",
        "critical": critical,
        "detail": detail,
        "fix_hint": fix_hint,
        "metrics": metrics or {},
    }


def _check_state_dir(state_dir: Path, *, apply_fix: bool) -> dict[str, Any]:
    if not state_dir.exists():
        if apply_fix:
            try:
                state_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(state_dir, 0o700)
            except OSError as exc:
                return _check_result(
                    "state_dir",
                    "fail",
                    f"Failed to create state directory {state_dir}: {exc}",
                    critical=True,
                    metrics={"path": str(state_dir), "error": str(exc)},
                )
            return _check_result(
                "state_dir",
                "pass",
                f"Created state directory {state_dir} (mode 0700).",
                metrics={"path": str(state_dir), "repaired": True},
            )
        return _check_result(
            "state_dir",
            "warn",
            f"State directory does not exist: {state_dir}",
            fix_hint=f"Run with --fix or create {state_dir}.",
            metrics={"path": str(state_dir)},
        )

    if not state_dir.is_dir():
        return _check_result(
            "state_dir",
            "fail",
            f"State path is not a directory: {state_dir}",
            critical=True,
            metrics={"path": str(state_dir)},
        )

    if not os.access(state_dir, os.R_OK | os.W_OK):
        return _check_result(
            "state_dir",
            "fail",
            f"State directory is not readable/writable: {state_dir}",
            critical=True,
            fix_hint=f"Adjust ownership/permissions on {state_dir}.",
            metrics={"path": str(state_dir)},
        )

    mode = stat.S_IMODE(state_dir.stat().st_mode)
    if mode & stat.S_IWOTH:
        if apply_fix:
            try:
                os.chmod(state_dir, mode & ~stat.S_IWOTH)
            except OSError as exc:
                return _check_result(
                    "state_dir",
                    "fail",
                    f"Failed to tighten permissions on {state_dir}: {exc}",
                    critical=True,
                    metrics={"path": str(state_dir), "error": str(exc)},
                )
            return _check_result(
                "state_dir",
                "pass",
                f"Removed world-writable bit on {state_dir}.",
                metrics={"path": str(state_dir), "repaired": True},
            )
        return _check_result(
            "state_dir",
            "warn",
            f"State directory is world-writable (mode {oct(mode)}): {state_dir}",
            fix_hint=f"Run `chmod o-w {state_dir}` or pass --fix.",
            metrics={"path": str(state_dir), "mode": oct(mode)},
        )

    return _check_result(
        "state_dir",
        "pass",
        f"State directory ready: {state_dir}",
        metrics={"path": str(state_dir), "mode": oct(mode)},
    )


def _inspect_sqlite_db(
    label: str,
    db_path: Path,
    *,
    apply_fix: bool,
    initialize_if_missing: bool = False,
) -> dict[str, Any]:
    if db_path.is_symlink():
        return _check_result(
            label,
            "fail",
            f"Refusing symlinked SQLite path: {db_path}",
            critical=True,
            fix_hint="Replace symlink with a regular SQLite file inside the state directory.",
            metrics={"path": str(db_path)},
        )

    if not db_path.exists():
        if apply_fix and initialize_if_missing:
            try:
                db_path.parent.mkdir(parents=True, exist_ok=True)
                with closing(sqlite3.connect(str(db_path))) as conn:
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.commit()
            except (OSError, sqlite3.DatabaseError) as exc:
                return _check_result(
                    label,
                    "fail",
                    f"Failed to initialize {db_path.name}: {exc}",
                    critical=True,
                    metrics={"path": str(db_path), "error": str(exc)},
                )
            return _check_result(
                label,
                "pass",
                f"Initialized {db_path.name} in WAL mode.",
                metrics={
                    "path": str(db_path),
                    "integrity": "ok",
                    "journal_mode": "wal",
                    "repaired": True,
                },
            )
        return _check_result(
            label,
            "warn",
            f"Database not yet initialized: {db_path}",
            fix_hint="Start INFJ-Bot once or pass --fix to initialize WAL state.",
            metrics={
                "path": str(db_path),
                "integrity": "missing",
                "journal_mode": None,
            },
        )

    try:
        with closing(sqlite3.connect(str(db_path))) as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            integrity = (
                str(row[0]).strip().lower() if row and row[0] is not None else "unknown"
            )
            if integrity != "ok":
                return _check_result(
                    label,
                    "fail",
                    f"SQLite integrity check failed for {db_path.name}: {integrity}",
                    critical=True,
                    fix_hint=f"Restore {db_path.name} from backup (`drift restore`).",
                    metrics={"path": str(db_path), "integrity": integrity},
                )

            jrow = conn.execute("PRAGMA journal_mode").fetchone()
            journal_mode = (
                str(jrow[0]).strip().lower()
                if jrow and jrow[0] is not None
                else "unknown"
            )
            repaired = False
            if journal_mode != "wal" and apply_fix:
                jrow = conn.execute("PRAGMA journal_mode=WAL").fetchone()
                journal_mode = (
                    str(jrow[0]).strip().lower()
                    if jrow and jrow[0] is not None
                    else journal_mode
                )
                conn.commit()
                repaired = journal_mode == "wal"

            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
    except sqlite3.DatabaseError as exc:
        return _check_result(
            label,
            "fail",
            f"Database error on {db_path.name}: {exc}",
            critical=True,
            fix_hint=f"Inspect or restore {db_path} from backup.",
            metrics={"path": str(db_path), "integrity": "error", "error": str(exc)},
        )

    if journal_mode != "wal":
        return _check_result(
            label,
            "warn",
            f"{db_path.name} integrity=ok, journal_mode={journal_mode} (recommended: wal).",
            fix_hint=f"Run `drift memory doctor --fix` to switch {db_path.name} to WAL mode.",
            metrics={
                "path": str(db_path),
                "integrity": "ok",
                "journal_mode": journal_mode,
                "table_count": len(tables),
            },
        )

    detail = f"{db_path.name} integrity=ok, journal_mode=wal ({len(tables)} tables)"
    if repaired:
        detail += " [repaired]"
    return _check_result(
        label,
        "pass",
        detail,
        metrics={
            "path": str(db_path),
            "integrity": "ok",
            "journal_mode": journal_mode,
            "table_count": len(tables),
            "repaired": repaired,
        },
    )


def _check_chroma_store(chroma_dir: Path, *, apply_fix: bool) -> dict[str, Any]:
    pkg_installed = importlib.util.find_spec("chromadb") is not None
    if not pkg_installed:
        return _check_result(
            "chroma_store",
            "fail",
            "Python package `chromadb` is not installed in the active environment.",
            critical=True,
            fix_hint="Install project dependencies (`pip install -e .`).",
            metrics={"path": str(chroma_dir), "chromadb_installed": False},
        )

    if not chroma_dir.exists():
        if apply_fix:
            try:
                chroma_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                return _check_result(
                    "chroma_store",
                    "fail",
                    f"Failed to create ChromaDB directory {chroma_dir}: {exc}",
                    critical=True,
                    metrics={
                        "path": str(chroma_dir),
                        "chromadb_installed": True,
                        "error": str(exc),
                    },
                )
            return _check_result(
                "chroma_store",
                "pass",
                f"Created ChromaDB directory {chroma_dir} (chromadb installed).",
                metrics={
                    "path": str(chroma_dir),
                    "chromadb_installed": True,
                    "repaired": True,
                },
            )
        return _check_result(
            "chroma_store",
            "warn",
            f"ChromaDB directory does not exist yet: {chroma_dir}",
            fix_hint="Run with --fix or start INFJ-Bot to initialize vector storage.",
            metrics={"path": str(chroma_dir), "chromadb_installed": True},
        )

    if not chroma_dir.is_dir() or not os.access(chroma_dir, os.R_OK | os.W_OK):
        return _check_result(
            "chroma_store",
            "fail",
            f"ChromaDB path is not a readable/writable directory: {chroma_dir}",
            critical=True,
            metrics={"path": str(chroma_dir), "chromadb_installed": True},
        )

    chroma_sqlite = chroma_dir / "chroma.sqlite3"
    if chroma_sqlite.exists():
        try:
            with closing(sqlite3.connect(str(chroma_sqlite))) as conn:
                row = conn.execute("PRAGMA integrity_check").fetchone()
                integrity = (
                    str(row[0]).strip().lower()
                    if row and row[0] is not None
                    else "unknown"
                )
                if integrity != "ok":
                    return _check_result(
                        "chroma_store",
                        "fail",
                        f"chroma.sqlite3 integrity check failed: {integrity}",
                        critical=True,
                        fix_hint="Restore ChromaDB directory from backup or rebuild vector index.",
                        metrics={"path": str(chroma_dir), "integrity": integrity},
                    )
                has_collections = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='collections'"
                ).fetchone()
                collections = (
                    int(conn.execute("SELECT COUNT(*) FROM collections").fetchone()[0])
                    if has_collections
                    else 0
                )
        except sqlite3.DatabaseError as exc:
            return _check_result(
                "chroma_store",
                "fail",
                f"ChromaDB SQLite error: {exc}",
                critical=True,
                metrics={"path": str(chroma_dir), "error": str(exc)},
            )
        return _check_result(
            "chroma_store",
            "pass",
            f"ChromaDB healthy at {chroma_dir} (integrity=ok, collections={collections}).",
            metrics={
                "path": str(chroma_dir),
                "chromadb_installed": True,
                "integrity": "ok",
                "collections": collections,
            },
        )

    return _check_result(
        "chroma_store",
        "pass",
        f"ChromaDB directory ready at {chroma_dir} (no collections persisted yet).",
        metrics={
            "path": str(chroma_dir),
            "chromadb_installed": True,
            "collections": 0,
        },
    )


def _init_reliability_schema(reliability_db: Path) -> None:
    reliability_db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(reliability_db))) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS memory_reliability (
                memory_id TEXT PRIMARY KEY,
                text TEXT,
                source_type TEXT DEFAULT 'bot_observation',
                base_confidence REAL DEFAULT 0.6,
                current_reliability REAL DEFAULT 0.6,
                created_at TEXT,
                last_reinforced TEXT,
                reinforcement_count INTEGER DEFAULT 0,
                contradiction_count INTEGER DEFAULT 0,
                decay_rate REAL DEFAULT 0.01,
                projection_flag INTEGER DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS contradictions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                memory_a_id TEXT,
                memory_b_id TEXT,
                contradiction_type TEXT,
                severity REAL,
                detected_at TEXT,
                resolution TEXT DEFAULT 'unresolved'
            )
        """)
        conn.commit()


def _check_reliability_health(
    reliability_db: Path, *, apply_fix: bool
) -> dict[str, Any]:
    if reliability_db.is_symlink():
        return _check_result(
            "memory_reliability",
            "fail",
            f"Refusing symlinked reliability database: {reliability_db}",
            critical=True,
            fix_hint="Replace symlink with a regular SQLite file inside the state directory.",
            metrics={"path": str(reliability_db)},
        )

    if not reliability_db.exists():
        if apply_fix:
            try:
                _init_reliability_schema(reliability_db)
            except (OSError, sqlite3.DatabaseError) as exc:
                return _check_result(
                    "memory_reliability",
                    "fail",
                    f"Failed to initialize memory reliability schema: {exc}",
                    critical=True,
                    metrics={"path": str(reliability_db), "error": str(exc)},
                )
            return _check_result(
                "memory_reliability",
                "pass",
                f"Initialized memory reliability schema at {reliability_db}.",
                metrics={
                    "path": str(reliability_db),
                    "total_memories": 0,
                    "unresolved_contradictions": 0,
                    "projection_flags": 0,
                    "repaired": True,
                },
            )
        return _check_result(
            "memory_reliability",
            "warn",
            f"Memory reliability DB not initialized: {reliability_db}",
            fix_hint=f"Run `drift memory doctor --fix` to initialize {reliability_db.name}.",
            metrics={"path": str(reliability_db)},
        )

    repaired = False
    try:
        with closing(sqlite3.connect(str(reliability_db))) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            required = {"memory_reliability", "contradictions"}
            if not required.issubset(tables):
                if apply_fix:
                    _init_reliability_schema(reliability_db)
                    repaired = True
                else:
                    missing = sorted(required - tables)
                    return _check_result(
                        "memory_reliability",
                        "warn",
                        f"Missing tables in {reliability_db.name}: {', '.join(missing)}",
                        fix_hint="Run `drift memory doctor --fix` to initialize missing tables.",
                        metrics={
                            "path": str(reliability_db),
                            "missing_tables": missing,
                        },
                    )

            total = int(
                conn.execute("SELECT COUNT(*) FROM memory_reliability").fetchone()[0]
            )
            low_rel = int(
                conn.execute(
                    "SELECT COUNT(*) FROM memory_reliability WHERE current_reliability < 0.35"
                ).fetchone()[0]
            )
            projections = int(
                conn.execute(
                    "SELECT COUNT(*) FROM memory_reliability WHERE projection_flag = 1"
                ).fetchone()[0]
            )
            unresolved = int(
                conn.execute(
                    "SELECT COUNT(*) FROM contradictions WHERE resolution = 'unresolved'"
                ).fetchone()[0]
            )
    except sqlite3.DatabaseError as exc:
        return _check_result(
            "memory_reliability",
            "fail",
            f"Unable to read memory reliability tables: {exc}",
            critical=True,
            metrics={"path": str(reliability_db), "error": str(exc)},
        )

    metrics = {
        "path": str(reliability_db),
        "total_memories": total,
        "low_reliability_count": low_rel,
        "projection_flags": projections,
        "unresolved_contradictions": unresolved,
        "repaired": repaired,
    }
    if unresolved > 0:
        detail = f"{unresolved} unresolved memory contradiction(s) across {total} tracked memories."
        if repaired:
            detail += " [missing tables repaired]"
        return _check_result(
            "memory_reliability",
            "warn",
            detail,
            fix_hint="Review and resolve contradictions via MemoryReliabilityEngine.resolve_contradiction().",
            metrics=metrics,
        )

    detail = (
        f"Reliability healthy: {total} tracked memories, "
        f"0 unresolved contradictions, {projections} projection flag(s)."
    )
    if repaired:
        detail += " [missing tables repaired]"
    return _check_result(
        "memory_reliability",
        "pass",
        detail,
        metrics=metrics,
    )


def _normalize_db_path(path: Path | str) -> Path:
    """Resolve parent directory without dereferencing a final-component symlink."""
    expanded = Path(path).expanduser()
    return expanded.parent.resolve() / expanded.name


def run_memory_doctor(
    *,
    state_dir: Path | str,
    chroma_dir: Path | str,
    reliability_db: Path | str | None = None,
    apply_fix: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    """Run all memory diagnostics and return a structured report."""
    resolved_state = Path(state_dir).expanduser().resolve()
    resolved_chroma = Path(chroma_dir).expanduser().resolve()
    resolved_reliability = (
        _normalize_db_path(reliability_db)
        if reliability_db is not None
        else resolved_state / RELIABILITY_DB_NAME
    )

    checks: list[dict[str, Any]] = []
    checks.append(_check_state_dir(resolved_state, apply_fix=apply_fix))

    for db_name in CORE_DATABASES:
        db_path = (
            resolved_reliability
            if db_name == RELIABILITY_DB_NAME
            else resolved_state / db_name
        )
        checks.append(
            _inspect_sqlite_db(
                f"sqlite:{db_path.name}",
                db_path,
                apply_fix=apply_fix,
                initialize_if_missing=True,
            )
        )

    checks.append(_check_chroma_store(resolved_chroma, apply_fix=apply_fix))
    checks.append(_check_reliability_health(resolved_reliability, apply_fix=apply_fix))

    passed = sum(1 for c in checks if c["status"] == "pass")
    warnings = sum(1 for c in checks if c["status"] == "warn")
    failures = sum(1 for c in checks if c["status"] == "fail")
    weighted = sum(
        1.0 if c["status"] == "pass" else (0.5 if c["status"] == "warn" else 0.0)
        for c in checks
    )
    score_pct = round((weighted / len(checks)) * 100) if checks else 100
    healthy = failures == 0 and (not strict or warnings == 0)

    return {
        "checked_at": datetime.now(UTC).isoformat(),
        "state_dir": str(resolved_state),
        "chroma_dir": str(resolved_chroma),
        "reliability_db": str(resolved_reliability),
        "health_score": score_pct,
        "healthy": healthy,
        "strict": strict,
        "summary": {
            "total": len(checks),
            "passed": passed,
            "warnings": warnings,
            "failures": failures,
        },
        "checks": checks,
    }


def _print_text_report(report: dict[str, Any]) -> None:
    icons = {"pass": "[✓]", "warn": "[!]", "fail": "[✗]"}
    status_label = "HEALTHY" if report["healthy"] else "ATTENTION REQUIRED"
    print(f"DRIFT Memory Doctor — {status_label} ({report['health_score']}%)")
    print(f"State dir:  {report['state_dir']}")
    print(f"Chroma dir: {report['chroma_dir']}")
    for check in report["checks"]:
        icon = icons.get(check["status"], "[-]")
        print(f"{icon} {check['name']}: {check['detail']}")
        if check["status"] != "pass" and check.get("fix_hint"):
            print(f"    Fix: {check['fix_hint']}")


def run(
    args,
    default_state_dir: Path,
    default_chroma_dir: Path,
    default_reliability_db: Path,
) -> int:
    """CLI entrypoint for `drift memory doctor`."""
    state_dir = args.state_dir or default_state_dir
    chroma_dir = args.chroma_dir or default_chroma_dir
    if args.reliability_db is not None:
        reliability_db = args.reliability_db
    elif args.state_dir is not None:
        reliability_db = args.state_dir / RELIABILITY_DB_NAME
    else:
        reliability_db = default_reliability_db

    report = run_memory_doctor(
        state_dir=state_dir,
        chroma_dir=chroma_dir,
        reliability_db=reliability_db,
        apply_fix=bool(getattr(args, "fix", False)),
        strict=bool(getattr(args, "strict", False)),
    )
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
    else:
        _print_text_report(report)
    return 0 if report["healthy"] else 1
