"""INFJ-Bot offline: import and look up selected excerpts from a DRIFT export."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path

MAX_FILE = 16 * 1024 * 1024
MAX_LINE = 512 * 1024
MAX_TURNS = 1000
SCHEMA = 1
APP_ID = 0x494E464A
TOKEN = re.compile(r"[^\W_]+", re.UNICODE)


def output(value):
    # Escaped JSON is deliberate: imported strings never become terminal escapes.
    print(json.dumps(value, ensure_ascii=True, indent=2))


def open_input(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Choose a regular DRIFT export file.")
        data = f.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError("Export exceeds 16 MiB; prepare a smaller selected export.")
    return data


def selected(data, first, last):
    if first < 1 or last < first or last - first >= MAX_TURNS:
        raise ValueError("Select a range of 1 to 1,000 physical lines.")
    lines = data.split(b"\n")
    if lines[-1] == b"":
        lines.pop()
    if last > len(lines):
        raise ValueError(f"Export has only {len(lines)} lines.")
    rows = []
    for num in range(first, last + 1):
        line = lines[num - 1]
        try:
            if not line or len(line) > MAX_LINE:
                raise ValueError
            row = json.loads(line.decode("utf-8"))
            if not isinstance(row, dict):
                raise TypeError
            stamp, user, bot = (row[k] for k in ("timestamp", "user", "bot"))
            if not all(isinstance(value, str) for value in (stamp, user, bot)):
                raise ValueError
            if not user.strip() and not bot.strip():
                raise ValueError
            if not stamp.strip():
                raise ValueError
            # Reject lone surrogate characters before any database write.
            user.encode("utf-8")
            bot.encode("utf-8")
        except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            raise ValueError(f"Line {num} is not a valid DRIFT chat turn.") from None
        rows.append((num, stamp, user, bot, hashlib.sha256(line).hexdigest()))
    return rows


def private_db_info(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Use a regular database file, not a link.")
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError(
            "Database is not private to your user. Choose a new file in a private folder."
        )
    return info


def open_db(path, write=False):
    if os.name != "posix":
        raise ValueError(
            "Run this pilot on Linux, macOS, or WSL on its Linux filesystem."
        )
    parent = path.parent.resolve(strict=True)
    parent_info = parent.stat()
    if parent_info.st_uid != os.geteuid() or parent_info.st_mode & 0o022:
        raise ValueError(
            "Use a database directory you own that others cannot write to."
        )
    path = parent / path.name
    try:
        private_db_info(path)
    except FileNotFoundError:
        if not write:
            raise ValueError(
                "No INFJ-Bot database exists; import an export first."
            ) from None
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        private_db_info(path)
    # Refuse nonprivate sidecars instead of trusting them during SQLite recovery.
    for tail in ("-journal", "-wal", "-shm"):
        try:
            private_db_info(path.with_name(path.name + tail))
        except FileNotFoundError:
            pass
    uri = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA trusted_schema=OFF")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def check_db(conn, initialize=False):
    identity = conn.execute("PRAGMA application_id").fetchone()[0]
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if initialize and (identity, version) == (0, 0):
        if conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
            raise ValueError("Refusing to write to an existing non-INFJ-Bot database.")
        conn.execute(
            "CREATE TABLE exports (digest TEXT PRIMARY KEY, name TEXT NOT NULL)"
        )
        conn.execute("""CREATE TABLE turns (
            export_digest TEXT NOT NULL REFERENCES exports(digest),
            line INTEGER NOT NULL, timestamp TEXT NOT NULL,
            user_text TEXT NOT NULL, bot_text TEXT NOT NULL, line_digest TEXT NOT NULL,
            PRIMARY KEY(export_digest, line))""")
        conn.execute(f"PRAGMA application_id={APP_ID}")
        conn.execute(f"PRAGMA user_version={SCHEMA}")
    elif (identity, version) != (APP_ID, SCHEMA):
        raise ValueError("Not a supported standalone INFJ-Bot database.")


def import_export(args):
    if args.export.resolve() == args.db.resolve():
        raise ValueError("The export and database must be separate files.")
    data = open_input(args.export)
    rows = selected(data, args.from_line, args.to_line)
    digest = hashlib.sha256(data).hexdigest()
    with closing(open_db(args.db, write=True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        check_db(conn, initialize=True)
        conn.execute(
            "INSERT INTO exports VALUES (?, ?) ON CONFLICT(digest) DO NOTHING",
            (digest, args.export.name),
        )
        before = conn.total_changes
        conn.executemany(
            """INSERT INTO turns VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(export_digest, line) DO NOTHING""",
            ((digest, *row) for row in rows),
        )
        added = conn.total_changes - before
    return {
        "imported_turns": added,
        "already_present": len(rows) - added,
        "export_sha256": digest,
        "selected_lines": [args.from_line, args.to_line],
    }


def describe(args):
    data = open_input(args.export)
    lines = data.split(b"\n")
    if lines[-1] == b"":
        lines.pop()
    return {
        "physical_lines": len(lines),
        "export_sha256": hashlib.sha256(data).hexdigest(),
    }


def find(args):
    words = set(TOKEN.findall(args.query.casefold()))
    if not words:
        raise ValueError("Search for at least one word.")
    if not 1 <= args.limit <= 50:
        raise ValueError("Limit must be between 1 and 50.")
    if args.export_sha256 and not re.fullmatch("[a-f0-9]{64}", args.export_sha256):
        raise ValueError("Use the 64-character export SHA-256 shown on import.")
    hits = []
    with closing(open_db(args.db)) as conn:
        check_db(conn)
        rows = conn.execute(
            """SELECT turns.*, exports.name FROM turns
            JOIN exports ON exports.digest=turns.export_digest
            WHERE (? IS NULL OR export_digest=?)""",
            (args.export_sha256, args.export_sha256),
        )
        for row in rows:
            for role in ("user", "bot") if args.role is None else (args.role,):
                quote = row[role + "_text"]
                score = len(words & set(TOKEN.findall(quote.casefold())))
                if score:
                    hits.append(
                        (
                            score,
                            row["timestamp"],
                            row["export_digest"],
                            row["line"],
                            {
                                "role": role,
                                "quote": quote,
                                "timestamp": row["timestamp"],
                                "source": row["name"],
                                "line": row["line"],
                                "export_sha256": row["export_digest"],
                                "line_sha256": row["line_digest"],
                            },
                        )
                    )
    hits.sort(key=lambda hit: hit[:4], reverse=True)
    return {
        "type": "transcript excerpts, not verified facts",
        "matches": [h[-1] for h in hits[: args.limit]],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("infj-bot.sqlite3"),
        help="Separate local database (default: ./infj-bot.sqlite3)",
    )
    commands = parser.add_subparsers(required=True)
    inspect = commands.add_parser(
        "inspect", help="Count export lines without displaying text"
    )
    inspect.add_argument("export", type=Path)
    inspect.set_defaults(run=describe)
    ingest = commands.add_parser(
        "import-drift", help="Import only the explicitly selected lines"
    )
    ingest.add_argument("export", type=Path)
    ingest.add_argument("--from-line", type=int, required=True)
    ingest.add_argument("--to-line", type=int, required=True)
    ingest.set_defaults(run=import_export)
    search = commands.add_parser(
        "find", help="Find exact excerpts and their provenance"
    )
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=10)
    search.add_argument("--role", choices=("user", "bot"))
    search.add_argument("--export-sha256")
    search.set_defaults(run=find)
    args = parser.parse_args()
    try:
        output(args.run(args))
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"INFJ-Bot: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
