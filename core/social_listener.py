"""Consent-First Social Listener — teaches DRIFT natural human warmth, pacing, and de-escalation.

Design invariants:
  1. Fail-closed Consent Gate: refuses to observe or ingest without explicit `consent_acknowledged=True`.
  2. Zero Raw Audio Retention: audio buffers are analyzed in RAM and discarded; PII/secrets are scrubbed.
  3. Memory Isolation (`source_type="social_observation"`): observations are strictly isolated from
     `user_explicit` facts so DRIFT never confuses overheard stories with the user's own history (AMWC M007).
  4. Outcome-Gated Learning: detects whether a listener response de-escalated or escalated tension;
     reinforces healthy empathy/pacing into Conversational Style notes and routes toxic/escalating
     patterns through Dreamer's Self-Check Gate as explicit anti-patterns.
"""

from __future__ import annotations

import io
import json
import math
import re
import sqlite3
import struct
import time
import wave
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from drift.core.config import DATA_DIR
from drift.core.emotional_field import EmotionalField
from drift.core.plugins.dreamer import Dreamer

SOCIAL_LISTENER_DB = DATA_DIR / "social_listener.db"

_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_PHONE_RE = re.compile(r"\b(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b")
_SECRET_RE = re.compile(r"\b(?:sk-|ghp_|AIza|drift_live_)[A-Za-z0-9_\-]{8,}\b")

DISTRESS_WORDS = frozenset(
    {
        "stressed",
        "anxious",
        "overwhelmed",
        "angry",
        "frustrated",
        "exhausted",
        "hurt",
        "worried",
        "scared",
        "stuck",
        "upset",
    }
)
CALM_WORDS = frozenset(
    {
        "thanks",
        "appreciate",
        "better",
        "helps",
        "makes sense",
        "breathe",
        "calm",
        "okay",
        "fair",
        "got it",
        "relief",
        "glad",
    }
)
WARM_LISTENING_CUES = (
    "i hear you",
    "that makes sense",
    "take your time",
    "sounds rough",
    "sounds heavy",
    "want to vent",
    "what do you need",
    "no rush",
    "fair point",
    "tell me more",
)
ESCALATION_CUES = (
    "calm down",
    "you always",
    "you never",
    "stop complaining",
    "overreacting",
    "whatever",
    "shut up",
    "your fault",
    "stupid",
)
VOICE_KILL_COMMANDS = (
    "drift stop listening",
    "drift pause",
    "drift forget",
)


def scrub_social_text(text: str) -> str:
    """Redact emails, phone numbers, and API keys before social pattern storage."""
    cleaned = _EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    cleaned = _PHONE_RE.sub("[REDACTED_PHONE]", cleaned)
    cleaned = _SECRET_RE.sub("[REDACTED_SECRET]", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_wav_prosody(wav_bytes: bytes) -> dict[str, float]:
    """Pure-stdlib PCM prosody extractor (duration, RMS energy, peak, silence ratio)."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        sample_rate = wf.getframerate() or 16000
        sample_width = wf.getsampwidth()
        channels = wf.getnchannels() or 1
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    if sample_width != 2 or not raw:
        return {
            "duration_sec": round(n_frames / float(sample_rate), 3),
            "rms_energy": 0.0,
            "peak_energy": 0.0,
            "silence_ratio": 1.0,
        }

    total_samples = len(raw) // 2
    samples = struct.unpack(f"<{total_samples}h", raw)
    if channels > 1:
        samples = samples[::channels]

    if not samples:
        return {
            "duration_sec": 0.0,
            "rms_energy": 0.0,
            "peak_energy": 0.0,
            "silence_ratio": 1.0,
        }

    norm_sq_sum = 0.0
    peak = 0.0
    silent = 0
    for s in samples:
        mag = abs(s) / 32768.0
        norm_sq_sum += mag * mag
        peak = max(peak, mag)
        if mag < 0.02:
            silent += 1

    rms = math.sqrt(norm_sq_sum / len(samples))
    return {
        "duration_sec": round(len(samples) / float(sample_rate), 3),
        "rms_energy": round(rms, 4),
        "peak_energy": round(peak, 4),
        "silence_ratio": round(silent / float(len(samples)), 4),
    }


def _estimate_turn_tension(text: str, prosody: dict[str, float] | None = None) -> float:
    lowered = text.lower()
    words = re.findall(r"[a-z']+", lowered)
    distress_hits = sum(1 for w in words if w in DISTRESS_WORDS)
    calm_hits = sum(1 for w in words if w in CALM_WORDS)
    exclamations = text.count("!")
    base = 0.25 + 0.18 * distress_hits + 0.06 * min(exclamations, 3) - 0.14 * calm_hits
    if prosody and prosody.get("rms_energy", 0.0) > 0.35:
        base += 0.10
    return max(0.0, min(1.0, round(base, 4)))


@dataclass
class SocialPattern:
    pattern_type: str  # "de_escalation" | "warm_cadence" | "anti_pattern"
    stance: str
    guidance: str
    tension_delta: float
    source_label: str
    source_type: str = "social_observation"


class SocialListener:
    """Consent-gated observer extracting personable communication style without wiretap storage."""

    def __init__(
        self,
        *,
        db_path: Path | None = None,
        emotional_field: EmotionalField | None = None,
        dreamer: Dreamer | None = None,
    ) -> None:
        self.db_path = str(db_path or SOCIAL_LISTENER_DB)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.emotional_field = emotional_field or EmotionalField()
        self.dreamer = dreamer or Dreamer()
        self.paused: bool = False
        self._init_db()

    def _init_db(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS social_patterns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recorded_epoch REAL NOT NULL,
                    timestamp TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_label TEXT NOT NULL,
                    pattern_type TEXT NOT NULL,
                    stance TEXT NOT NULL,
                    tension_delta REAL NOT NULL,
                    guidance TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def pause(self) -> None:
        self.paused = True

    def resume(self) -> None:
        self.paused = False

    def forget_recent(self, seconds: float = 300.0) -> int:
        """Delete social observations recorded within the last `seconds`."""
        cutoff = time.time() - max(0.0, float(seconds))
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute(
                "DELETE FROM social_patterns WHERE recorded_epoch >= ?", (cutoff,)
            )
            conn.commit()
            return int(cur.rowcount)

    def _assert_consent(self, consent_acknowledged: bool) -> None:
        if not consent_acknowledged:
            raise PermissionError(
                "SocialListener blocked: explicit consent_acknowledged=True is required."
            )
        if self.paused:
            raise RuntimeError("SocialListener is currently paused.")

    def ingest_transcript_turns(
        self,
        turns: list[dict[str, Any]],
        *,
        consent_acknowledged: bool,
        source_label: str = "offline_transcript",
    ) -> dict[str, Any]:
        """Analyze speaker turns for pacing, de-escalation, and anti-patterns.

        Each turn is `{"speaker": "A", "text": "...", "prosody": {...}}`.
        """
        self._assert_consent(consent_acknowledged)
        scrubbed_turns: list[dict[str, Any]] = []
        for turn in turns:
            text = scrub_social_text(str(turn.get("text") or ""))
            if not text:
                continue
            lowered = text.lower()
            if any(cmd in lowered for cmd in VOICE_KILL_COMMANDS):
                removed = self.forget_recent(seconds=300.0)
                self.pause()
                return {
                    "status": "halted_by_voice_command",
                    "forgotten_records": removed,
                    "patterns_saved": 0,
                }
            prosody = (
                turn.get("prosody") if isinstance(turn.get("prosody"), dict) else None
            )
            scrubbed_turns.append(
                {
                    "speaker": str(turn.get("speaker") or "speaker"),
                    "text": text,
                    "word_count": len(text.split()),
                    "tension": _estimate_turn_tension(text, prosody),
                }
            )

        extracted: list[SocialPattern] = []
        anti_patterns = 0
        de_escalations = 0

        # Evaluate 3-turn triads: Speaker A (distress) -> Speaker B (response) -> Speaker A (outcome)
        for i in range(len(scrubbed_turns) - 2):
            t_a1 = scrubbed_turns[i]
            t_b = scrubbed_turns[i + 1]
            t_a2 = scrubbed_turns[i + 2]
            if t_a1["speaker"] == t_b["speaker"]:
                continue

            resp_lower = t_b["text"].lower()
            tension_delta = round(t_a1["tension"] - t_a2["tension"], 4)
            has_escalation_cue = any(cue in resp_lower for cue in ESCALATION_CUES)
            has_warm_cue = any(cue in resp_lower for cue in WARM_LISTENING_CUES)

            if has_escalation_cue or tension_delta < -0.10:
                # Escalated or toxic response -> route through Dreamer Self-Check as anti-pattern
                anti_patterns += 1
                self.dreamer.audit_dream_thought(
                    f"Overheard escalating reply ({t_b['text'][:120]}) increased tension",
                    tension=max(0.80, t_a2["tension"]),
                )
                extracted.append(
                    SocialPattern(
                        pattern_type="anti_pattern",
                        stance="hold_space",
                        guidance=(
                            "Avoid dismissive or blaming replies during tension; "
                            "listen steadily and keep tone non-defensive."
                        ),
                        tension_delta=tension_delta,
                        source_label=source_label,
                    )
                )
            elif (tension_delta >= 0.08 or has_warm_cue) and t_a1["tension"] >= 0.35:
                de_escalations += 1
                chosen_stance = (
                    "hold_space" if t_b["word_count"] <= 22 else "complement"
                )
                self.emotional_field.apply_lesson_adjustment(
                    "stressed", chosen_stance, delta=0.05
                )
                extracted.append(
                    SocialPattern(
                        pattern_type="de_escalation",
                        stance=chosen_stance,
                        guidance=(
                            f"Concise empathetic reflection (~{t_b['word_count']} words, "
                            f"stance={chosen_stance}) lowered speaker tension by {tension_delta:+.2f}."
                        ),
                        tension_delta=tension_delta,
                        source_label=source_label,
                    )
                )

        # Cadence summary if turns were calm and natural
        if scrubbed_turns and not extracted:
            avg_words = round(
                sum(t["word_count"] for t in scrubbed_turns) / len(scrubbed_turns), 1
            )
            extracted.append(
                SocialPattern(
                    pattern_type="warm_cadence",
                    stance="mirror",
                    guidance=(
                        f"Natural conversational pacing observed (~{avg_words} words/turn); "
                        "keep replies grounded, warm, and unhurried."
                    ),
                    tension_delta=0.0,
                    source_label=source_label,
                )
            )

        now_epoch = time.time()
        now_iso = datetime.now().isoformat()
        with sqlite3.connect(self.db_path) as conn:
            for pat in extracted:
                conn.execute(
                    """
                    INSERT INTO social_patterns (
                        recorded_epoch, timestamp, source_type, source_label,
                        pattern_type, stance, tension_delta, guidance
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now_epoch,
                        now_iso,
                        pat.source_type,
                        pat.source_label,
                        pat.pattern_type,
                        pat.stance,
                        pat.tension_delta,
                        pat.guidance,
                    ),
                )
            conn.commit()

        return {
            "status": "ok",
            "source_type": "social_observation",
            "turns_processed": len(scrubbed_turns),
            "de_escalations": de_escalations,
            "anti_patterns": anti_patterns,
            "patterns_saved": len(extracted),
            "patterns": [pat.__dict__ for pat in extracted],
        }

    def ingest_audio_file(
        self,
        audio_path: Path,
        *,
        consent_acknowledged: bool,
        speaker: str = "speaker",
    ) -> dict[str, Any]:
        """Stage 1 offline audio trainer: extracts WAV prosody + transcribes via voice.py."""
        self._assert_consent(consent_acknowledged)
        resolved = audio_path.expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"Audio file not found: {resolved}")

        prosody: dict[str, float] = {}
        if resolved.suffix.lower() == ".wav":
            prosody = extract_wav_prosody(resolved.read_bytes())

        from drift.core.plugins import voice

        try:
            transcript = voice.transcribe(str(resolved))
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                f"Offline audio transcription requires `{exc.name}` (install faster-whisper); "
                "or pass a .json/.txt transcript file instead."
            ) from exc

        return self.ingest_transcript_turns(
            [{"speaker": speaker, "text": transcript, "prosody": prosody}],
            consent_acknowledged=consent_acknowledged,
            source_label=f"audio:{resolved.name}",
        )

    def get_style_guidance(self, limit: int = 3) -> list[dict[str, Any]]:
        """Return latest distilled conversational style notes (isolated from user facts)."""
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT pattern_type, stance, tension_delta, guidance, source_label, timestamp
                FROM social_patterns
                ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def format_prompt_snippet(self) -> str:
        """Compact [Conversational Style] hint for DRIFT's waking companion prompt."""
        notes = self.get_style_guidance(limit=2)
        if not notes:
            return ""
        lines = ["CONVERSATIONAL STYLE (learned from consenting social observations):"]
        for item in notes:
            lines.append(f"  - [{item['pattern_type']}] {item['guidance']}")
        return "\n".join(lines)


class LiveRoomListener:
    """Stage 2 consent-gated live microphone observer (RAM-only audio buffers)."""

    def __init__(
        self,
        listener: SocialListener,
        *,
        consent_acknowledged: bool,
        energy_threshold: float = 0.03,
        clip_seconds: float = 6.0,
    ) -> None:
        if not consent_acknowledged:
            raise PermissionError(
                "LiveRoomListener requires explicit consent_acknowledged=True before opening microphone."
            )
        self.listener = listener
        self.consent_acknowledged = consent_acknowledged
        self.energy_threshold = energy_threshold
        self.clip_seconds = clip_seconds

    def capture_once(self) -> dict[str, Any]:
        """Record one short RAM-only clip, skip silence via energy VAD, transcribe, discard audio."""
        from drift.core.plugins import voice

        wav_bytes = voice.record_audio(duration=self.clip_seconds)
        prosody = extract_wav_prosody(wav_bytes)
        if prosody["rms_energy"] < self.energy_threshold:
            return {"status": "silence_skipped", "prosody": prosody}

        # Transcribe in a temporary buffer/file only for faster-whisper, then immediately delete
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=True) as tmp:
            tmp.write(wav_bytes)
            tmp.flush()
            text = voice.transcribe(tmp.name)

        return self.listener.ingest_transcript_turns(
            [{"speaker": "room", "text": text, "prosody": prosody}],
            consent_acknowledged=self.consent_acknowledged,
            source_label="live_room_ram_vad",
        )


def parse_plain_transcript(text: str) -> list[dict[str, str]]:
    """Parse `Speaker: utterance` lines from a plain text transcript."""
    turns: list[dict[str, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" in line:
            speaker, body = line.split(":", 1)
            turns.append(
                {"speaker": speaker.strip() or "speaker", "text": body.strip()}
            )
        else:
            turns.append({"speaker": "speaker", "text": line})
    return turns
