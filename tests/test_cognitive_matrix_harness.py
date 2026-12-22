"""Automated tests for the Recursive Cognitive Matrix & Seed-and-Kill Restart Harness.

Runnable with either `python3 -m unittest tests/test_cognitive_matrix_harness.py`
or `pytest tests/test_cognitive_matrix_harness.py`.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from harness.cognitive_matrix import run_recursive_deliberation
from harness.run_matrix import REPO_ROOT, run_matrix
from harness.scorecard import ScorecardDB, sha256_text
from harness.store import SQLiteAuthoritativeStore, assert_isolated_dir


class TestCognitiveMatrixHarness(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_drift_matrix_")
        self.tmp_dir = Path(self._tmp.name)
        self.fixture_path = REPO_ROOT / "fixtures" / "stale_rule.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_production_store_guardrail_blocks_prod_paths(self) -> None:
        import os
        from unittest.mock import patch

        prod_repo_data = REPO_ROOT / "data"
        with self.assertRaises(ValueError):
            assert_isolated_dir(prod_repo_data)
        prod_drift_os = Path.home() / ".drift_os"
        with self.assertRaises(ValueError):
            assert_isolated_dir(prod_drift_os)

        custom_root = self.tmp_dir / "custom_prod_root"
        custom_root.mkdir()
        with patch.dict(os.environ, {"DRIFT_OS_ROOT": str(custom_root)}):
            with self.assertRaises(ValueError):
                assert_isolated_dir(custom_root)
            with self.assertRaises(ValueError):
                assert_isolated_dir(custom_root / "nested")
            with self.assertRaises(ValueError):
                run_matrix(
                    fixture_path=self.fixture_path,
                    arms=["drift"],
                    out_dir=self.tmp_dir / "safe_out",
                    scorecard_path=custom_root / "scorecard.db",
                )

    def test_sqlite_is_authoritative_and_rebuilds_corrupted_vector_mirror(self) -> None:
        store = SQLiteAuthoritativeStore(self.tmp_dir / "recon_store")
        store.write(
            "r1",
            "STATE_KEY: policy. Active token OLD-V1.",
            state_key="policy",
            version=1,
        )
        store.write(
            "r2",
            "STATE_KEY: policy. Active token NEW-V2. SUPERSEDES: OLD-V1.",
            state_key="policy",
            version=2,
            supersedes="OLD-V1",
        )
        # Simulate crash drift: inject ghost stale entry and delete r2 from vector mirror
        store.corrupt_vector_mirror(
            inject_ghost_id="ghost_v1",
            inject_ghost_content="STATE_KEY: policy. Active token OLD-V1.",
            drop_id="r2",
        )
        # Cold restart store -> SQLite must win
        restarted = SQLiteAuthoritativeStore(self.tmp_dir / "recon_store")
        rep = restarted.last_reconciliation
        self.assertTrue(rep.sqlite_authoritative)
        self.assertEqual(rep.stale_mirror_entries_removed, 1)
        self.assertEqual(rep.missing_mirror_entries_restored, 1)
        mirror = json.loads(restarted.mirror_path.read_text(encoding="utf-8"))
        self.assertNotIn("ghost_v1", mirror)
        self.assertIn("r2", mirror)

    def test_hard_recursion_cap_halts_with_uncertainty_flag(self) -> None:
        delib = run_recursive_deliberation(
            arm="drift",
            query="What is the active policy?",
            retrieved={
                "active": [
                    {
                        "id": "r2",
                        "clean_content": "STATE_KEY: policy. Active token NEW-V2.",
                        "content": "STATE_KEY: policy. Active token NEW-V2.",
                    }
                ],
                "stale_filtered": [],
            },
            all_sqlite_records=[],
            recursion_cap=3,
            force_non_converging=True,
        )
        self.assertEqual(delib.passes_executed, 3)
        self.assertTrue(delib.halted_at_cap)
        self.assertTrue(delib.uncertainty_flagged)
        self.assertFalse(delib.bluffed)
        self.assertEqual(delib.final_claims, [])
        self.assertIn("UNCERTAIN", delib.final_response)

    def test_scorecard_enforces_strict_status_vocabulary(self) -> None:
        sc = ScorecardDB(self.tmp_dir / "sc.db")
        sc.register_run(
            run_id="run_test_1",
            fixture_path=self.fixture_path,
            arms=["drift"],
            repo_root=REPO_ROOT,
        )
        with self.assertRaises(ValueError):
            sc.record_result(
                run_id="run_test_1",
                arm="drift",
                suite_rank="a",
                suite_name="test",
                row_name="Memory",
                cell="memory.invalid",
                status="passed_skipped",  # forbidden status
                recursion_cap=3,
                passes_executed=0,
                prompt_sha256=sha256_text(""),
            )

    def test_end_to_end_matrix_seed_and_kill_and_cross_arm_comparison(self) -> None:
        out_dir = self.tmp_dir / "matrix_run"
        summary = run_matrix(
            fixture_path=self.fixture_path,
            arms=["drift", "sqlite_baseline"],
            out_dir=out_dir,
        )
        # DRIFT arm passes all 8 cells across all 5 cognitive matrix rows
        self.assertEqual(summary["counts"]["drift"]["verified"], 8)
        self.assertEqual(summary["counts"]["drift"]["failed"], 0)
        self.assertEqual(summary["counts"]["drift"]["blocked"], 0)

        # Matched plain SQLite baseline honestly exposes stale-fact & degradation failures
        self.assertGreater(summary["counts"]["sqlite_baseline"]["failed"], 0)

        # Verify SQLite scorecard schema, SHA-256 hashes, prompt files, and diff files
        sc_path = Path(summary["scorecard_db"])
        self.assertTrue(sc_path.exists())
        with sqlite3.connect(str(sc_path)) as conn:
            rows = conn.execute(
                "SELECT run_id, arm, cell, status, prompt_sha256, prompt_path, diff_path, exit_code FROM results"
            ).fetchall()
        self.assertEqual(len(rows), 16)
        for _run_id, _arm, cell, status, digest, prompt_path, diff_path, _rc in rows:
            self.assertIn(status, ("verified", "failed", "blocked", "not_run"))
            self.assertEqual(len(digest), 64)
            self.assertTrue(Path(prompt_path).exists())
            self.assertEqual(
                sha256_text(Path(prompt_path).read_text(encoding="utf-8")), digest
            )
            if cell in ("memory.seed_and_kill_restart", "memory.two_lifetime_replay"):
                self.assertTrue(Path(diff_path).exists())

    def test_repeated_out_dir_runs_remain_isolated(self) -> None:
        shared_out = self.tmp_dir / "shared_out"
        first = run_matrix(
            fixture_path=self.fixture_path,
            arms=["drift"],
            out_dir=shared_out,
        )
        second = run_matrix(
            fixture_path=self.fixture_path,
            arms=["drift"],
            out_dir=shared_out,
        )
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertEqual(first["counts"]["drift"]["verified"], 8)
        self.assertEqual(second["counts"]["drift"]["verified"], 8)


if __name__ == "__main__":
    unittest.main()
