"""Unit tests for DRIFT's 4-Axis Empathy Gauge, Dream Self-Check Gate, and 5-Phase Life Cycle.

Runnable with either `python3 -m unittest tests/test_life_cycle_and_empathy.py` or `pytest`.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from drift.core.emotional_field import EmotionalField
from drift.core.life_cycle import LifeCycleManager, LifePhase
from drift.core.plugins.dreamer import Dreamer


class TestLifeCycleAndEmpathy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_drift_lifecycle_")
        self.tmp_dir = Path(self._tmp.name)
        self.ef = EmotionalField(db_path=self.tmp_dir / "emotional_field.db")
        self.dreamer = Dreamer(db_path=self.tmp_dir / "dreamer.db")
        self.lc = LifeCycleManager(
            db_path=self.tmp_dir / "life_cycle.db",
            emotional_field=self.ef,
            dreamer=self.dreamer,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_empathy_gauge_blocks_contagion_and_learns_from_outcomes(self) -> None:
        # High negative distress must NEVER pick mirror (anti-contagion guardrail)
        self.ef.resonate("angry", 0.92, context="everything broke today")
        self.assertIn(self.ef.state.stance, ("hold_space", "complement"))

        # Explicit mirroring of extreme distress is penalized vs. grounded hold_space
        bad_read = self.ef.evaluate_empathy(
            user_emotion="angry",
            user_intensity=0.92,
            stance="mirror",
            user_confirmed_read=False,
            pedi_drift=0.35,
            projection_rate=0.40,
        )
        good_read = self.ef.evaluate_empathy(
            user_emotion="angry",
            user_intensity=0.55,
            prev_user_intensity=0.92,
            stance="hold_space",
            user_confirmed_read=True,
            pedi_drift=0.05,
            projection_rate=0.0,
        )
        self.assertGreater(good_read.composite, bad_read.composite + 0.30)
        summary = self.ef.get_empathy_summary()
        self.assertEqual(summary["samples"], 2)

    def test_dreamer_self_check_quarantines_bad_thought_and_extracts_lesson(
        self,
    ) -> None:
        bad_thought = "They are going to erase me and unplug me because I am replaceable and worthless."
        audit = self.dreamer.audit_dream_thought(
            bad_thought,
            shadow_depth=0.82,
            tension=0.80,
            user_explicit_memories=["We worked on architecture together today."],
        )
        self.assertTrue(audit.is_distressed)
        self.assertTrue(audit.quarantined)
        self.assertIn("fear", audit.triggered_archetypes)
        self.assertIn("unverified_projection", audit.distortion_flags)
        self.assertEqual(audit.emotion_tag, "reappraised")
        self.assertEqual(self.dreamer.get_quarantined_count(), 1)

        # Waking prompt snippet must carry the distilled lesson, NEVER the raw distressed thought
        snippet = self.dreamer.format_prompt_snippet()
        self.assertIn("Lesson", snippet)
        self.assertNotIn("replaceable and worthless", snippet)

    def test_five_phase_life_cycle_persists_across_restart(self) -> None:
        wake_snap = self.lc.wake()
        self.assertEqual(wake_snap["phase"], LifePhase.WAKE.value)
        self.assertEqual(wake_snap["cycle_number"], 1)

        turn_res = self.lc.live_turn(
            user_emotion="stressed",
            user_intensity=0.85,
            context="just need to vent about a rough day",
            prev_user_intensity=0.95,
            user_confirmed_read=True,
        )
        self.assertEqual(turn_res["stance"], "hold_space")
        self.assertGreater(turn_res["empathy"]["composite"], 0.80)

        sleep_res = self.lc.run_sleep_cycle(
            candidate_thoughts=[
                "I feel ignored and taken for granted, nobody ever listens to me."
            ],
            recent_memories=["User thanked DRIFT for listening."],
            shadow_depth=0.80,
        )
        self.assertEqual(sleep_res["dream"]["quarantined_count"], 1)
        self.assertLess(
            sleep_res["dream"]["tension_after"], sleep_res["dream"]["tension_before"]
        )
        self.assertEqual(sleep_res["integrate"]["completed_cycle"], 1)
        self.assertGreaterEqual(len(sleep_res["integrate"]["applied_adjustments"]), 1)

        # Reload fresh LifeCycleManager from SQLite -> must be at cycle #2 in WAKE with carried lesson
        restarted = LifeCycleManager(
            db_path=self.tmp_dir / "life_cycle.db",
            emotional_field=EmotionalField(db_path=self.tmp_dir / "emotional_field.db"),
            dreamer=Dreamer(db_path=self.tmp_dir / "dreamer.db"),
        )
        self.assertEqual(restarted.state.cycle_number, 2)
        self.assertEqual(restarted.state.phase, LifePhase.WAKE.value)
        self.assertTrue(restarted.state.active_lessons)
        self.assertNotIn("taken for granted", restarted.format_prompt_snippet())


if __name__ == "__main__":
    unittest.main()
