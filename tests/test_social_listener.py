"""Unit tests for DRIFT's Consent-First Social Listener (Stage 1 & Stage 2 invariants).

Runnable with either `python3 -m unittest tests/test_social_listener.py` or `pytest`.
"""

from __future__ import annotations

import io
import math
import struct
import tempfile
import unittest
import wave
from pathlib import Path

from drift.core.emotional_field import EmotionalField
from drift.core.plugins.dreamer import Dreamer
from drift.core.social_listener import (
    LiveRoomListener,
    SocialListener,
    extract_wav_prosody,
    parse_plain_transcript,
    scrub_social_text,
)


def _make_sine_wav(duration_sec: float = 0.25, amplitude: float = 0.4) -> bytes:
    sr = 16000
    n_frames = int(sr * duration_sec)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        samples = [
            int(32767 * amplitude * math.sin(2.0 * math.pi * 440.0 * i / sr))
            for i in range(n_frames)
        ]
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


class TestSocialListener(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_social_listener_")
        self.tmp_dir = Path(self._tmp.name)
        self.ef = EmotionalField(db_path=self.tmp_dir / "ef.db")
        self.dreamer = Dreamer(db_path=self.tmp_dir / "dreamer.db")
        self.listener = SocialListener(
            db_path=self.tmp_dir / "social.db",
            emotional_field=self.ef,
            dreamer=self.dreamer,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_consent_gate_is_fail_closed(self) -> None:
        with self.assertRaises(PermissionError):
            self.listener.ingest_transcript_turns(
                [{"speaker": "A", "text": "hello"}], consent_acknowledged=False
            )
        with self.assertRaises(PermissionError):
            LiveRoomListener(self.listener, consent_acknowledged=False)

    def test_pii_scrubbing_and_wav_prosody(self) -> None:
        cleaned = scrub_social_text(
            "Reach me at alice@example.com or 555-867-5309 with token sk-1234567890abcdef"
        )
        self.assertNotIn("alice@example.com", cleaned)
        self.assertNotIn("555-867-5309", cleaned)
        self.assertNotIn("sk-1234567890abcdef", cleaned)

        prosody = extract_wav_prosody(_make_sine_wav(duration_sec=0.25, amplitude=0.5))
        self.assertAlmostEqual(prosody["duration_sec"], 0.25, places=2)
        self.assertGreater(prosody["rms_energy"], 0.30)
        self.assertLess(prosody["silence_ratio"], 0.20)

    def test_deescalation_vs_antipattern_learning_and_voice_kill_command(self) -> None:
        turns = parse_plain_transcript(
            """
            Alex: I am super stressed and overwhelmed about everything today!
            Sam: I hear you, take your time — sounds heavy. Want to vent?
            Alex: Thanks, I appreciate that, feeling a little calmer already.
            """
        )
        res = self.listener.ingest_transcript_turns(
            turns, consent_acknowledged=True, source_label="podcast_clip_1"
        )
        self.assertEqual(res["source_type"], "social_observation")
        self.assertEqual(res["de_escalations"], 1)
        self.assertEqual(res["anti_patterns"], 0)
        self.assertIn("CONVERSATIONAL STYLE", self.listener.format_prompt_snippet())

        # Escalating / dismissive exchange must be captured as an anti-pattern + quarantined in Dreamer
        toxic = [
            {"speaker": "A", "text": "I feel hurt and frustrated by how this went."},
            {
                "speaker": "B",
                "text": "Calm down, you are overreacting and it is your fault.",
            },
            {"speaker": "A", "text": "I am furious and angry now!"},
        ]
        res_toxic = self.listener.ingest_transcript_turns(
            toxic, consent_acknowledged=True, source_label="conflict_clip"
        )
        self.assertEqual(res_toxic["anti_patterns"], 1)
        self.assertGreaterEqual(self.dreamer.get_quarantined_count(), 1)

        # Voice kill command immediately erases recent observations and pauses listener
        kill_res = self.listener.ingest_transcript_turns(
            [{"speaker": "A", "text": "Hey DRIFT forget that please"}],
            consent_acknowledged=True,
        )
        self.assertEqual(kill_res["status"], "halted_by_voice_command")
        self.assertGreaterEqual(kill_res["forgotten_records"], 1)
        self.assertTrue(self.listener.paused)


if __name__ == "__main__":
    unittest.main()
