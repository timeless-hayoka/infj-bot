import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/sample-drift.jsonl"


class StandaloneTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = self.root / "test.sqlite3"

    def call(self, *args, status=0):
        p = subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                str(ROOT / "infj_bot.py"),
                "--db",
                str(self.db),
                *map(str, args),
            ],
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(p.returncode, status, p.stderr)
        return json.loads(p.stdout) if status == 0 else p.stderr

    def ingest(self, src=FIXTURE, first=1, last=2, status=0):
        return self.call(
            "import-drift", src, "--from-line", first, "--to-line", last, status=status
        )

    def test_inspect_does_not_show_text_or_create_database(self):
        self.assertEqual(self.call("inspect", FIXTURE)["physical_lines"], 3)
        self.assertFalse(self.db.exists())

    def test_selection_persists_across_processes_with_provenance(self):
        receipt = self.ingest()
        self.assertEqual(receipt["imported_turns"], 2)
        hits = self.call("find", "Thursday", "--role", "user")["matches"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(
            (hits[0]["line"], hits[0]["quote"]),
            (2, "Correction: the sample appointment moved to Thursday."),
        )
        self.assertEqual(
            hits[0]["export_sha256"], hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
        )
        self.assertEqual(
            hits[0]["line_sha256"],
            hashlib.sha256(FIXTURE.read_bytes().split(b"\n")[1]).hexdigest(),
        )
        self.assertEqual(self.call("find", "gardening")["matches"], [])

    def test_duplicate_import_is_idempotent(self):
        self.ingest()
        again = self.ingest()
        self.assertEqual((again["imported_turns"], again["already_present"]), (0, 2))
        self.assertEqual(
            len(self.call("find", "appointment", "--role", "user")["matches"]), 2
        )

    def test_bad_selected_line_does_not_write_partial_import(self):
        broken = self.root / "broken.jsonl"
        broken.write_bytes(FIXTURE.read_bytes().split(b"\n")[0] + b"\n{}\n")
        self.assertIn("Line 2", self.ingest(broken, status=2))
        self.assertFalse(self.db.exists())

    def test_other_database_untouched(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TABLE other (id INTEGER)")
        self.db.chmod(0o600)
        prior = self.db.read_bytes()
        self.assertIn("refusing", self.ingest(status=2).lower())
        self.assertEqual(self.db.read_bytes(), prior)

    def test_label_bot_claim_as_quote_and_scope_by_export(self):
        receipt = self.ingest()
        result = self.call(
            "find",
            "Thursday",
            "--role",
            "bot",
            "--export-sha256",
            receipt["export_sha256"],
        )
        self.assertEqual(result["type"], "transcript excerpts, not verified facts")
        self.assertEqual(result["matches"][0]["quote"], "I noted Thursday.")

    def test_accepts_non_iso_drift_timestamp_as_written(self):
        exported = self.root / "legacy.jsonl"
        row = {
            "timestamp": "Dec 12, 2026 at 1:00 PM",
            "user": "Legacy example.",
            "bot": "Noted.",
        }
        exported.write_text(json.dumps(row) + "\n")
        self.assertEqual(self.ingest(exported, last=1)["imported_turns"], 1)
        hit = self.call("find", "Legacy")["matches"][0]
        self.assertEqual(hit["timestamp"], row["timestamp"])

    def test_rejects_existing_nonprivate_database_without_modifying_it(self):
        self.ingest()
        prior = self.db.read_bytes()
        self.db.chmod(0o644)
        self.assertIn("not private", self.ingest(status=2))
        self.assertEqual(self.db.read_bytes(), prior)
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o644)

    def test_rejects_symlink_database_path(self):
        self.ingest()
        original = self.db
        self.db = self.root / "link.sqlite3"
        self.db.symlink_to(original)
        self.assertIn("not a link", self.ingest(status=2))

    def test_rejects_directory_writable_by_others(self):
        shared = self.root / "shared"
        shared.mkdir()
        shared.chmod(0o777)
        self.db = shared / "test.sqlite3"
        self.assertIn("others cannot write", self.ingest(status=2))
        self.assertFalse(self.db.exists())

    def test_new_db_private_on_posix(self):
        self.ingest()
        if sys.platform != "win32":
            self.assertEqual(self.db.stat().st_mode & 0o077, 0)


if __name__ == "__main__":
    unittest.main()
