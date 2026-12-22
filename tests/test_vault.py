"""Unit tests for SvalbardVault, PEDIEngine, Lantern-4 veto, and GlobalWorkspace degraded mode.

Runnable with either `python3 -m unittest tests/test_vault.py` or `pytest tests/test_vault.py`.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from drift.core import global_workspace, pedi_metrics, svalbard_vault


class TestSvalbardAndPEDI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_svalbard_")
        self.tmp_dir = Path(self._tmp.name)
        self.vault_path = str(self.tmp_dir / "svalbard_ledger.jsonl")
        self.sig_path = f"{self.vault_path}.sig"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _patch_vault_paths(self, secret: str = "unit-test-vault-secret"):
        return patch.multiple(
            svalbard_vault,
            VAULT_PATH=self.vault_path,
            SIG_PATH=self.sig_path,
            VAULT_SECRET=secret,
        )

    def test_vault_hash_chain_and_tamper_detection(self) -> None:
        with self._patch_vault_paths():
            vault = svalbard_vault.SvalbardVault()
            self.assertEqual(vault.latest_hash, "0" * 64)
            vault.deposit_core_memory(
                "m1",
                "user one",
                "sys one",
                {
                    "coherence": 0.86,
                    "resonance": 0.88,
                    "tension": 0.12,
                    "shadow_depth": 0.1,
                },
            )
            vault.deposit_core_memory(
                "m2",
                "user two",
                "sys two",
                {
                    "coherence": 0.88,
                    "resonance": 0.90,
                    "tension": 0.10,
                    "shadow_depth": 0.1,
                },
            )
            self.assertTrue(vault.verify_identity_integrity(full_chain=True))

            # Tamper with detached HMAC signature -> O(1) verification must fail
            Path(self.sig_path).write_text("0" * 64, encoding="utf-8")
            self.assertFalse(vault.verify_identity_integrity(full_chain=False))

            # Restore valid signature, then tamper with block payload -> full_chain must fail
            vault._sign_root_hash(vault.latest_hash)
            self.assertTrue(vault.verify_identity_integrity(full_chain=False))
            lines = Path(self.vault_path).read_text(encoding="utf-8").splitlines()
            first = json.loads(lines[0])
            first["event_summary"] = "TAMPERED"
            lines[0] = json.dumps(first)
            Path(self.vault_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.assertFalse(vault.verify_identity_integrity(full_chain=True))

    def test_production_default_secret_fails_closed(self) -> None:
        default_placeholder = (
            "default_dev_secret_do_not_use_in_prod"  # pragma: allowlist secret
        )
        with (
            self._patch_vault_paths(secret=default_placeholder),
            patch.dict(os.environ, {"DRIFT_ENV": "production"}),
            self.assertRaises(RuntimeError),
        ):
            svalbard_vault.SvalbardVault()

    def test_pedi_states_hold_stable_correcting_and_evolving(self) -> None:
        with self._patch_vault_paths():
            vault = svalbard_vault.SvalbardVault()
            engine = pedi_metrics.PEDIEngine(vault)

            # Empty vault -> HOLD_NO_BLOCKS
            _state, corr, status = engine.evaluate_cycle(
                {"coherence": 0.85, "resonance": 0.85, "tension": 0.1}
            )
            self.assertEqual(status, "HOLD_NO_BLOCKS")
            self.assertEqual(corr, 0.0)

            # 5 all-zero poison blocks -> HOLD_COLD_START (never 0.166 phantom crisis)
            for idx in range(5):
                vault.deposit_core_memory(
                    f"zero_{idx}",
                    "u",
                    "s",
                    {
                        "coherence": 0.0,
                        "resonance": 0.0,
                        "tension": 0.0,
                        "shadow_depth": 0.0,
                    },
                )
            _, corr_zero, status_zero = engine.evaluate_cycle(
                {"coherence": 0.85, "resonance": 0.85, "tension": 0.1}
            )
            self.assertEqual(status_zero, "HOLD_COLD_START")
            self.assertEqual(corr_zero, 0.0)

            # Seed 4 healthy blocks around coherence=0.55, resonance=0.55, tension=0.35
            for idx in range(4):
                vault.deposit_core_memory(
                    f"healthy_{idx}",
                    "u",
                    "s",
                    {
                        "coherence": 0.55,
                        "resonance": 0.55,
                        "tension": 0.35,
                        "shadow_depth": 0.1,
                    },
                )

            # Near-anchor state -> STABLE
            engine_stable = pedi_metrics.PEDIEngine(vault)
            _, corr_s, status_s = engine_stable.evaluate_cycle(
                {"coherence": 0.56, "resonance": 0.54, "tension": 0.35}
            )
            self.assertEqual(status_s, "STABLE")
            self.assertEqual(corr_s, 0.0)

            # High drift + strong positive improvement -> EVOLVING
            engine_evo = pedi_metrics.PEDIEngine(vault)
            _, corr_e, status_e = engine_evo.evaluate_cycle(
                {"coherence": 0.98, "resonance": 0.98, "tension": 0.02}
            )
            self.assertEqual(status_e, "EVOLVING")
            self.assertEqual(corr_e, 0.0)

            # Severe negative drift -> CORRECTING (blends state back toward anchor)
            engine_corr = pedi_metrics.PEDIEngine(vault)
            _, corr_c, status_c = engine_corr.evaluate_cycle(
                {"coherence": 0.05, "resonance": 0.05, "tension": 0.95}
            )
            self.assertEqual(status_c, "CORRECTING")
            self.assertGreater(corr_c, 0.05)

    def test_global_workspace_lantern4_veto_and_degraded_startup(self) -> None:
        ws_db = self.tmp_dir / "workspace.db"
        with (
            self._patch_vault_paths(),
            patch.object(
                global_workspace,
                "SvalbardVault",
                side_effect=OSError("disk unavailable"),
            ),
        ):
            # Must NOT call sys.exit(1); enters degraded passthrough mode
            ws = global_workspace.GlobalWorkspace(db_path=ws_db)
            self.assertTrue(ws.vault_degraded)
            self.assertIn("vault_init_error", ws.vault_degraded_reason)
            resp, reg_state, status = ws.execute_cli_cycle(
                {"coherence": 0.8, "resonance": 0.92, "tension": 0.1},
                "hello there friend checking continuity today",
                lambda text, _st: f"echo:{text}",
            )
            self.assertEqual(status, "HOLD_DEGRADED")
            self.assertTrue(resp.startswith("echo:"))
            self.assertEqual(reg_state["coherence"], 0.8)

            # Verify Lantern-4 veto thresholds directly
            approved_low, _ = ws._lantern_4_veto("short", "short", {"resonance": 0.5})
            self.assertFalse(approved_low)
            approved_q, quarantined = ws._lantern_4_veto(
                "one two three four five six",
                "one two three four five six seven eight nine ten eleven",
                {"resonance": 0.90, "shadow_depth": 0.82},
            )
            self.assertTrue(approved_q)
            self.assertTrue(quarantined)


if __name__ == "__main__":
    unittest.main()
