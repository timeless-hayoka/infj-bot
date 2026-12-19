import logging
import os
import sqlite3
import time
from pathlib import Path


def _default_cache_path() -> Path:
    os_root = os.getenv("DRIFT_OS_ROOT")
    if os_root:
        return Path(os_root).expanduser() / "drift_gen_cache.sqlite3"
    try:
        from drift.config_adapter import DATA_DIR

        return Path(DATA_DIR) / "drift_gen_cache.sqlite3"
    except (ImportError, OSError):
        return Path.home() / ".drift" / "drift_gen_cache.sqlite3"


class DiskGenCache:
    def __init__(self, path: Path | None = None, max_entries: int = 1024):
        if path is None:
            path = _default_cache_path()
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_entries = max_entries
        self._conn = sqlite3.connect(
            str(self.path), timeout=10, check_same_thread=False
        )
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA temp_store=MEMORY;")

        with self._conn:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS cache (k TEXT PRIMARY KEY, v TEXT, ts INTEGER)"
            )

    def get(self, key: str) -> str | None:
        cur = self._conn.execute("SELECT v FROM cache WHERE k = ?", (key,))
        row = cur.fetchone()
        if not row:
            return None
        # update timestamp to reflect recent use
        try:
            self._conn.execute(
                "UPDATE cache SET ts = ? WHERE k = ?", (int(time.time()), key)
            )
            self._conn.commit()
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
        return row[0]

    def set(self, key: str, value: str) -> None:
        ts = int(time.time())
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO cache (k, v, ts) VALUES (?, ?, ?)",
                (key, value, ts),
            )

        import random

        # Enforce max entries probabilistically (5% chance) to save DB cycles
        if random.random() < 0.05:
            cur = self._conn.execute("SELECT COUNT(1) FROM cache")
            count = cur.fetchone()[0]
            if count > self.max_entries:
                to_delete = count - self.max_entries
                with self._conn:
                    self._conn.execute(
                        "DELETE FROM cache WHERE k IN (SELECT k FROM cache ORDER BY ts ASC LIMIT ?)",
                        (to_delete,),
                    )
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

    def close(self):
        try:
            self._conn.close()
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
