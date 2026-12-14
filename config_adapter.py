"""Unified state-root and path contract for Project DRIFT.

This adapter is the single source of truth for durable runtime paths during the
unification of drift, DRIFT, and hive_mind. It implements a strict Singleton
pattern to enforce a single data root (~/.drift_os).
"""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:

    def load_dotenv(*_args, **_kwargs) -> bool:  # type: ignore[misc]
        return False


logger = logging.getLogger("drift_os.config_adapter")

PROJECT_ROOT_PATH = Path(__file__).resolve().parent


def migrate_legacy_sqlite_database(
    legacy_path: str | Path, canonical_path: str | Path
) -> bool:
    """Copy a legacy SQLite database once, without overwriting canonical state.

    SQLite's backup API produces a consistent database even when the source uses
    WAL mode.  A hard link publishes the completed temporary file atomically and
    fails safely if another process created the canonical database first.
    """
    legacy = Path(legacy_path).expanduser().resolve()
    canonical = Path(canonical_path).expanduser().resolve()
    if legacy == canonical or canonical.exists() or not legacy.is_file():
        return False

    canonical.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{canonical.name}.", suffix=".migrating", dir=canonical.parent
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        with (
            closing(sqlite3.connect(legacy)) as source,
            closing(sqlite3.connect(temporary)) as target,
        ):
            source.backup(target)
        try:
            os.link(temporary, canonical)
        except FileExistsError:
            return False
        logger.info("Migrated legacy SQLite state from %s to %s", legacy, canonical)
        return True
    finally:
        temporary.unlink(missing_ok=True)


def _bootstrap_local_venv_site_packages() -> None:
    candidates = [
        PROJECT_ROOT_PATH
        / ".venv"
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages",
        PROJECT_ROOT_PATH
        / "venv"
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages",
    ]
    for candidate in candidates:
        if candidate.exists():
            candidate_str = str(candidate)
            if candidate_str not in sys.path:
                sys.path.insert(0, candidate_str)
            break


_bootstrap_local_venv_site_packages()


class _ConfigAdapter:
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialize()
        return cls._instance

    def _initialize(self):
        # The Canonical Root
        self.root_dir = Path(
            os.getenv("DRIFT_OS_ROOT", str(Path.home() / ".drift_os"))
        ).resolve()

        # Core Subdirectories
        self.config_dir = self.root_dir / "config"
        self.sqlite_dir = self.root_dir / "memory" / "sqlite"
        self.chroma_dir = self.root_dir / "memory" / "chroma"
        self.logs_dir = self.root_dir / "logs"

        # Ensure directories exist
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.sqlite_dir.mkdir(parents=True, exist_ok=True)
        self.chroma_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)

        # Optional cold-tier paths from ~/.drift_os/config/storage.env
        storage_env = self.config_dir / "storage.env"
        if storage_env.is_file():
            load_dotenv(storage_env, override=False)

    def get_db_path(self, db_name: str) -> str:
        """Returns the absolute path to a unified SQLite database."""
        if not db_name.endswith(".db"):
            db_name += ".db"
        return str(self.sqlite_dir / db_name)

    def get_chroma_dir(self) -> str:
        """Returns the absolute path to the unified ChromaDB directory."""
        return str(self.chroma_dir)

    def get_log_path(self, log_name: str) -> str:
        """Returns the absolute path to a unified log file."""
        if not log_name.endswith(".log") and "." not in log_name:
            log_name += ".log"
        return str(self.logs_dir / log_name)

    def get_config_path(self, config_name: str) -> str:
        """Returns the absolute path to a unified config file."""
        return str(self.config_dir / config_name)

    @property
    def DATA_ROOT(self) -> str:
        return str(self.root_dir)


# Expose the singleton instance
ConfigAdapter = _ConfigAdapter()

# ----------------------------------------------------------------------------
# Legacy Constant Exports (Compatibility Spine for Phase 2)
# These wrap the Singleton so we don't break existing files before they migrate.
# ----------------------------------------------------------------------------

ADAPTER = "drift_os"
PROJECT_ROOT = PROJECT_ROOT_PATH
STATE_ROOT = Path(ConfigAdapter.DATA_ROOT)
DATA_ROOT = Path(ConfigAdapter.DATA_ROOT)
DATA_DIR = Path(ConfigAdapter.DATA_ROOT)

SQLITE_DIR = Path(ConfigAdapter.sqlite_dir)
MEMORY_DIR = SQLITE_DIR

CONFIG_DIR = Path(ConfigAdapter.config_dir)
LOGS_DIR = Path(ConfigAdapter.logs_dir)


def get_anchor_vault_root() -> Path | None:
    """Resolve ANCHOR vault root from explicit env or ANCHOR_DATA_ROOT."""
    explicit = os.getenv("ANCHOR_VAULT_ROOT", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    anchor_root = os.getenv("ANCHOR_DATA_ROOT", "").strip()
    if anchor_root:
        return Path(anchor_root).expanduser() / "AnchorVault"
    return None


def get_anchor_knowledge_dir() -> Path | None:
    """Canonical markdown/file knowledge corpus under AnchorVault."""
    vault_root = get_anchor_vault_root()
    if vault_root is None:
        return None
    knowledge = vault_root / "knowledge"
    return knowledge if knowledge.is_dir() else None


def get_anchor_knowledge_chroma_dir() -> Path | None:
    """Chroma persistence for vault-backed document RAG."""
    knowledge = get_anchor_knowledge_dir()
    if knowledge is None:
        return None
    return knowledge / ".chroma"


_anchor_root = os.getenv("ANCHOR_DATA_ROOT", "").strip()
_anchor_vault = get_anchor_vault_root()
ANCHOR_VAULT_ROOT = _anchor_vault
ANCHOR_KNOWLEDGE_DIR = get_anchor_knowledge_dir()

if _anchor_root:
    _cold = Path(_anchor_root).expanduser() / "Datasets" / "training"
    COLD_STORAGE_DIR = _cold
else:
    COLD_STORAGE_DIR = Path(ConfigAdapter.chroma_dir / "cold_storage")
RECON_DIR = Path(ConfigAdapter.chroma_dir / "recon")
EVALS_DIR = Path(
    Path(_anchor_root).expanduser() / "Anchor" / "benchmarks"
    if _anchor_root
    else ConfigAdapter.chroma_dir / "evals"
)

_vault_chroma = get_anchor_knowledge_chroma_dir()
if _vault_chroma is not None:
    _vault_chroma.mkdir(parents=True, exist_ok=True)
    CHROMA_DIR = _vault_chroma
    PERSIST_DIRECTORY = _vault_chroma
else:
    CHROMA_DIR = Path(ConfigAdapter.get_chroma_dir())
    PERSIST_DIRECTORY = CHROMA_DIR

# Databases
BEING_DB = ConfigAdapter.get_db_path("being")
BODY_DB = ConfigAdapter.get_db_path("body")
ARCHITECTURE_DB = ConfigAdapter.get_db_path("architecture")
ASPIRATIONS_DB = ConfigAdapter.get_db_path("aspirations")
COGNITIVE_FACTORY_DB = ConfigAdapter.get_db_path("cognitive_factory")
CONSISTENCY_EVAL_DB = ConfigAdapter.get_db_path("consistency_eval")
EMOTIONAL_FIELD_DB = ConfigAdapter.get_db_path("emotional_field")
EXPLORER_DB = ConfigAdapter.get_db_path("explorer")
GOALS_DB = ConfigAdapter.get_db_path("goals")
GROWTH_DB = ConfigAdapter.get_db_path("growth")
HEALTH_DB = ConfigAdapter.get_db_path("health")
HUMANITY_DB = ConfigAdapter.get_db_path("humanity")
HOMEOSTASIS_DB = ConfigAdapter.get_db_path("homeostasis")
IIT_DB = ConfigAdapter.get_db_path("iit")
INTUITION_DB = ConfigAdapter.get_db_path("intuition")
METACOGNITION_DB = ConfigAdapter.get_db_path("metacognition")
MODE_DISCRIMINATION_DB = ConfigAdapter.get_db_path("mode_discrimination")
PHYSICS_DB = ConfigAdapter.get_db_path("physics")
PREFS_DB = ConfigAdapter.get_db_path("prefs")
PREDICTOR_DB = ConfigAdapter.get_db_path("predictor")
RELATIONSHIP_DB = ConfigAdapter.get_db_path("relationship")
RELIABILITY_DB = ConfigAdapter.get_db_path("reliability")
SCHEDULER_DB = ConfigAdapter.get_db_path("scheduler")
SELF_EVAL_DB = ConfigAdapter.get_db_path("self_eval")
SELF_MODIFY_AUDIT_DB = ConfigAdapter.get_db_path("self_modify_audit")
SELF_MODIFY_DB = ConfigAdapter.get_db_path("self_modify")
SHADOW_DB = ConfigAdapter.get_db_path("shadow")
TEMPORAL_DB = ConfigAdapter.get_db_path("temporal")
VALUES_DB = ConfigAdapter.get_db_path("values")
WORKSPACE_DB = ConfigAdapter.get_db_path("workspace")

# Others
HISTORY_PATH = ConfigAdapter.get_db_path("history")
TOOL_AUDIT_PATH = Path(ConfigAdapter.get_log_path("tool_audit"))
