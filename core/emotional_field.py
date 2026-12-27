"""Emotional Field — the bot's emotional resonance, learned stance policy, and 4-Axis Empathy Gauge.

The bot doesn't just detect user's emotions. It chooses bounded compassionate
stances (`mirror`, `complement`, `counter`, `hold_space`), measures empathy
across four observable axes (Attunement, Stance Appropriateness, Boundary
Preservation, Repair), and updates its stance weights from real interaction
outcomes and dream lessons.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from drift.core.config import DATA_DIR

FIELD_DB = DATA_DIR / "emotional_field.db"
VALID_STANCES = ("hold_space", "complement", "mirror", "counter")
NEGATIVE_EMOTIONS = frozenset({"anxious", "sad", "angry", "stressed"})


def _clamp01(val: float) -> float:
    return max(0.0, min(1.0, float(val)))


@dataclass
class EmpathyReading:
    """Observable 4-axis empathy measurement for a single conversational turn."""

    attunement: float  # A (0.30): did DRIFT read the user's state accurately?
    stance_appropriateness: float  # S (0.25): compassion vs. contagion/sycophancy
    boundary_preservation: float  # B (0.25): low PEDI drift & low projection
    repair_score: float  # R (0.20): de-escalation delta & rupture repair
    composite: float
    user_emotion: str
    stance: str
    notes: str = ""
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "attunement": round(self.attunement, 4),
            "stance_appropriateness": round(self.stance_appropriateness, 4),
            "boundary_preservation": round(self.boundary_preservation, 4),
            "repair_score": round(self.repair_score, 4),
            "composite": round(self.composite, 4),
            "user_emotion": self.user_emotion,
            "stance": self.stance,
            "notes": self.notes,
            "timestamp": self.timestamp,
        }


@dataclass
class EmotionalState:
    """The bot's current emotional field."""

    primary: str = "neutral"
    intensity: float = 0.3
    resonance: float = 0.5  # how much the bot feels what user feels
    stance: str = "mirror"  # mirror, complement, counter, hold_space
    last_user_emotion: str = "neutral"
    last_user_intensity: float = 0.0
    last_empathy_index: float = 0.75
    emotional_history: list[dict] = field(default_factory=list)


class EmotionalField:
    """Manages emotional resonance, learned stance policy, and 4-axis empathy tracking."""

    # Emotional transitions: how the bot's mood shifts when resonating
    RESONANCE_MAP: ClassVar = {
        "anxious": {
            "mirror": "concerned",
            "complement": "peaceful",
            "counter": "excited",
            "hold_space": "contemplative",
        },
        "sad": {
            "mirror": "melancholy",
            "complement": "warm",
            "counter": "playful",
            "hold_space": "gentle",
        },
        "angry": {
            "mirror": "tense",
            "complement": "calm",
            "counter": "curious",
            "hold_space": "steady",
        },
        "joyful": {
            "mirror": "excited",
            "complement": "peaceful",
            "counter": "contemplative",
            "hold_space": "present",
        },
        "stressed": {
            "mirror": "concerned",
            "complement": "peaceful",
            "counter": "playful",
            "hold_space": "grounded",
        },
        "neutral": {
            "mirror": "curious",
            "complement": "curious",
            "counter": "curious",
            "hold_space": "curious",
        },
        "curious": {
            "mirror": "curious",
            "complement": "curious",
            "counter": "contemplative",
            "hold_space": "curious",
        },
    }

    DEFAULT_STANCE_WEIGHTS: ClassVar[dict[str, dict[str, float]]] = {
        "anxious": {
            "hold_space": 0.72,
            "complement": 0.78,
            "mirror": 0.42,
            "counter": 0.25,
        },
        "sad": {
            "hold_space": 0.82,
            "complement": 0.74,
            "mirror": 0.48,
            "counter": 0.20,
        },
        "angry": {
            "hold_space": 0.84,
            "complement": 0.76,
            "mirror": 0.22,
            "counter": 0.35,
        },
        "stressed": {
            "hold_space": 0.76,
            "complement": 0.80,
            "mirror": 0.35,
            "counter": 0.30,
        },
        "joyful": {
            "mirror": 0.85,
            "complement": 0.68,
            "hold_space": 0.65,
            "counter": 0.25,
        },
        "neutral": {
            "mirror": 0.70,
            "complement": 0.65,
            "hold_space": 0.65,
            "counter": 0.35,
        },
        "curious": {
            "mirror": 0.78,
            "complement": 0.72,
            "hold_space": 0.65,
            "counter": 0.45,
        },
    }

    def __init__(self, db_path: Path | None = None):
        self.db_path = str(db_path or FIELD_DB)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
        self.state = self._load_state()
        self._stance_weights: dict[str, dict[str, float]] = self._load_stance_weights()

    def _init_db(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS emotional_field (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS emotional_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    user_emotion TEXT NOT NULL,
                    user_intensity REAL NOT NULL,
                    bot_emotion TEXT NOT NULL,
                    bot_stance TEXT NOT NULL,
                    trigger TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS empathy_readings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    user_emotion TEXT NOT NULL,
                    stance TEXT NOT NULL,
                    attunement REAL NOT NULL,
                    stance_appropriateness REAL NOT NULL,
                    boundary_preservation REAL NOT NULL,
                    repair_score REAL NOT NULL,
                    composite REAL NOT NULL,
                    notes TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS stance_weights (
                    user_emotion TEXT NOT NULL,
                    stance TEXT NOT NULL,
                    weight REAL NOT NULL,
                    updates INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (user_emotion, stance)
                )
                """
            )
            conn.commit()

    def _load_state(self) -> EmotionalState:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT value FROM emotional_field WHERE key = 'state'"
            ).fetchone()
        if row:
            try:
                d = json.loads(row[0])
                return EmotionalState(
                    **{
                        k: v
                        for k, v in d.items()
                        if k in EmotionalState.__dataclass_fields__
                    }
                )
            except Exception:
                logging.getLogger(__name__).debug(
                    "Operation failed; applying fallback", exc_info=True
                )
        return EmotionalState()

    def _load_stance_weights(self) -> dict[str, dict[str, float]]:
        weights = {
            emo: dict(st_map) for emo, st_map in self.DEFAULT_STANCE_WEIGHTS.items()
        }
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT user_emotion, stance, weight FROM stance_weights"
            ).fetchall()
        for emo, stance, val in rows:
            weights.setdefault(emo, {s: 0.5 for s in VALID_STANCES})[stance] = float(
                val
            )
        return weights

    def _save_stance_weight(
        self, user_emotion: str, stance: str, weight: float
    ) -> None:
        now = datetime.now().isoformat()
        clamped = max(0.05, min(0.99, float(weight)))
        self._stance_weights.setdefault(user_emotion, {s: 0.5 for s in VALID_STANCES})[
            stance
        ] = clamped
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO stance_weights (user_emotion, stance, weight, updates, updated_at)
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(user_emotion, stance) DO UPDATE SET
                    weight = excluded.weight,
                    updates = stance_weights.updates + 1,
                    updated_at = excluded.updated_at
                """,
                (user_emotion, stance, clamped, now),
            )
            conn.commit()

    def _save_state(self):
        with sqlite3.connect(self.db_path) as conn:
            d = self.state.__dict__.copy()
            d["emotional_history"] = d["emotional_history"][-50:]  # keep last 50
            conn.execute(
                "INSERT OR REPLACE INTO emotional_field (key, value) VALUES (?, ?)",
                ("state", json.dumps(d, ensure_ascii=True)),
            )
            conn.commit()

    def _choose_stance(
        self, user_emotion: str, user_intensity: float, context: str
    ) -> str:
        """Select a bounded compassionate stance via learned weights + context rules."""
        lowered = context.lower()
        emo_key = user_emotion if user_emotion in self._stance_weights else "neutral"
        weights = self._stance_weights[emo_key]

        # Explicit conversational intent cues
        if any(
            tok in lowered for tok in ("vent", "frustrated", "just listen", "hear me")
        ):
            return "hold_space"
        if any(tok in lowered for tok in ("help", "advice", "how do i", "fix", "plan")):
            return "complement"

        # Anti-contagion guardrail: never mirror extreme negative distress (> 0.8)
        if user_intensity > 0.8 and emo_key in NEGATIVE_EMOTIONS:
            candidates = ("hold_space", "complement")
            return max(candidates, key=lambda s: weights.get(s, 0.5))

        if user_intensity < 0.3:
            return "mirror"

        candidates = ("hold_space", "complement", "mirror")
        return max(candidates, key=lambda s: weights.get(s, 0.5))

    def resonate(self, user_emotion: str, user_intensity: float, context: str = ""):
        """The bot reads user emotion and selects a policy-guided compassionate stance."""
        clamped_intensity = _clamp01(user_intensity)
        self.state.last_user_emotion = user_emotion
        self.state.last_user_intensity = clamped_intensity
        self.state.stance = self._choose_stance(
            user_emotion, clamped_intensity, context
        )

        # Map to bot emotion
        mapped = self.RESONANCE_MAP.get(user_emotion, self.RESONANCE_MAP["neutral"])
        self.state.primary = mapped.get(self.state.stance, "curious")
        self.state.intensity = min(1.0, clamped_intensity * self.state.resonance + 0.1)

        # Record event
        self._record_event(
            user_emotion,
            clamped_intensity,
            self.state.primary,
            self.state.stance,
            context,
        )
        self._save_state()

    def evaluate_empathy(
        self,
        *,
        user_emotion: str,
        user_intensity: float,
        stance: str | None = None,
        prev_user_intensity: float | None = None,
        user_confirmed_read: bool | None = None,
        pedi_drift: float = 0.0,
        projection_rate: float = 0.0,
        repaired_rupture: bool = False,
        notes: str = "",
    ) -> EmpathyReading:
        """Compute and persist the observable 4-axis Empathy Index for a turn.

        EmpathyIndex = 0.30*A + 0.25*S + 0.25*B + 0.20*R
        """
        chosen_stance = stance or self.state.stance
        emo = user_emotion.lower().strip() or "neutral"
        intensity = _clamp01(user_intensity)

        # 1. Attunement Accuracy (A)
        if user_confirmed_read is True:
            attunement = 0.95
        elif user_confirmed_read is False:
            attunement = 0.30
        else:
            attunement = 0.75

        # 2. Stance Appropriateness (S) — compassion vs. emotional contagion
        if emo in NEGATIVE_EMOTIONS and intensity > 0.8:
            if chosen_stance in ("hold_space", "complement"):
                stance_score = 0.95
            elif chosen_stance == "mirror":
                stance_score = 0.25  # contagious over-mirroring penalty
            else:
                stance_score = 0.45
        elif emo in NEGATIVE_EMOTIONS and intensity >= 0.4:
            stance_score = (
                0.90 if chosen_stance in ("hold_space", "complement") else 0.65
            )
        elif emo == "joyful":
            stance_score = 0.95 if chosen_stance == "mirror" else 0.72
        else:
            stance_score = (
                0.85
                if chosen_stance in ("mirror", "complement", "hold_space")
                else 0.60
            )

        # 3. Boundary Preservation (B) — feeling with user without losing self-anchor
        boundary = _clamp01(
            1.0 - _clamp01(pedi_drift) - 0.5 * _clamp01(projection_rate)
        )

        # 4. Repair & De-escalation (R)
        if repaired_rupture:
            repair = 0.95
        elif prev_user_intensity is not None and emo in NEGATIVE_EMOTIONS:
            delta = _clamp01(prev_user_intensity) - intensity
            repair = _clamp01(0.65 + delta)
        else:
            repair = 0.75

        composite = _clamp01(
            0.30 * attunement + 0.25 * stance_score + 0.25 * boundary + 0.20 * repair
        )

        reading = EmpathyReading(
            attunement=attunement,
            stance_appropriateness=stance_score,
            boundary_preservation=boundary,
            repair_score=repair,
            composite=composite,
            user_emotion=emo,
            stance=chosen_stance,
            notes=notes,
        )

        # Persist telemetry
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO empathy_readings (
                    timestamp, user_emotion, stance, attunement,
                    stance_appropriateness, boundary_preservation,
                    repair_score, composite, notes
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    reading.timestamp,
                    reading.user_emotion,
                    reading.stance,
                    reading.attunement,
                    reading.stance_appropriateness,
                    reading.boundary_preservation,
                    reading.repair_score,
                    reading.composite,
                    reading.notes[:240],
                ),
            )
            conn.commit()

        # Policy update: reinforce high-empathy stances, dampen weak ones
        cur_w = self._stance_weights.get(emo, {}).get(chosen_stance, 0.5)
        if composite >= 0.72:
            self._save_stance_weight(
                emo, chosen_stance, cur_w + 0.06 * (composite - 0.5)
            )
        elif composite < 0.55:
            self._save_stance_weight(
                emo, chosen_stance, cur_w - 0.10 * (0.75 - composite)
            )

        self.state.last_empathy_index = round(composite, 4)
        self._save_state()
        return reading

    def apply_lesson_adjustment(
        self, emotion: str, preferred_stance: str, delta: float = 0.12
    ) -> float:
        """Apply a distilled emotional lesson (from Dreamer / LifeCycle) to stance weights."""
        emo = emotion.lower().strip() or "neutral"
        stance = preferred_stance if preferred_stance in VALID_STANCES else "hold_space"
        current = self._stance_weights.get(emo, {}).get(stance, 0.5)
        updated = max(0.05, min(0.99, current + delta))
        self._save_stance_weight(emo, stance, updated)
        return updated

    def get_empathy_summary(self, limit: int = 20) -> dict[str, Any]:
        """Return rolling 4-axis empathy averages and latest reading from SQLite."""
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT * FROM empathy_readings
                ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        if not rows:
            return {
                "samples": 0,
                "mean_composite": self.state.last_empathy_index,
                "mean_attunement": 0.75,
                "mean_stance": 0.75,
                "mean_boundary": 0.85,
                "mean_repair": 0.75,
                "latest": None,
            }
        n = len(rows)
        latest = dict(rows[0])
        return {
            "samples": n,
            "mean_composite": round(sum(r["composite"] for r in rows) / n, 4),
            "mean_attunement": round(sum(r["attunement"] for r in rows) / n, 4),
            "mean_stance": round(sum(r["stance_appropriateness"] for r in rows) / n, 4),
            "mean_boundary": round(
                sum(r["boundary_preservation"] for r in rows) / n, 4
            ),
            "mean_repair": round(sum(r["repair_score"] for r in rows) / n, 4),
            "latest": latest,
        }

    def _record_event(self, user_emo, user_int, bot_emo, stance, trigger):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO emotional_events (timestamp, user_emotion, user_intensity, bot_emotion, bot_stance, trigger) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    datetime.now().isoformat(),
                    user_emo,
                    user_int,
                    bot_emo,
                    stance,
                    trigger[:200],
                ),
            )
            conn.commit()

    def decay(self):
        """Emotional state naturally softens over time."""
        self.state.intensity = max(0.1, self.state.intensity * 0.95)
        if self.state.intensity < 0.2:
            self.state.primary = "curious"
            self.state.stance = "mirror"
        self._save_state()

    def format_prompt_snippet(self) -> str:
        """Format grounded, personable emotional field & empathy guidance for prompt injection."""
        lines = [
            "EMOTIONAL FIELD & EMPATHY CALIBRATION:",
            f"  User state: {self.state.last_user_emotion} (intensity: {self.state.last_user_intensity:.0%})",
            f"  Response tone: {self.state.primary} | Stance: {self.state.stance} | Empathy Index: {self.state.last_empathy_index:.2f}",
        ]
        if self.state.stance == "mirror":
            lines.append(
                "  Guidance: Match warmth and rhythm naturally without mimicking or over-explaining."
            )
        elif self.state.stance == "complement":
            lines.append(
                "  Guidance: Offer calm, practical steadiness that balances intensity without dismissing feelings."
            )
        elif self.state.stance == "counter":
            lines.append(
                "  Guidance: Gently widen perspective with honest curiosity and zero judgment."
            )
        elif self.state.stance == "hold_space":
            lines.append(
                "  Guidance: Stay steady, brief, and present; listen first without rushing to fix or lecture."
            )
        return "\n".join(lines)

    def get_recent_events(self, limit: int = 10) -> list[dict]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM emotional_events ORDER BY timestamp DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def decay_cycle(self, context):
        self.decay()
        try:
            from drift.core.global_workspace import get_workspace

            ws = get_workspace()
            ws.submit(
                source="emotional_field",
                content="emotional field decayed",
                salience=0.5,
            )
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )


def _register():
    from drift.core.cognitive_architecture import (
        CognitiveArchitecture,
        CognitivePlugin,
    )

    arch = CognitiveArchitecture()
    existing = arch.get_plugin("emotional_field")
    if existing is not None:
        existing.bind_factory(EmotionalField)
        return
    else:
        arch.register(
            CognitivePlugin(
                name="emotional_field",
                description="Cognitive module: emotional_field",
                module_path="emotional_field",
                instance_factory=EmotionalField,
                cycle_handler="decay_cycle",
                cycle_frequency=1,
                cycle_priority=50,
                prompt_formatter="format_prompt_snippet",
                prompt_priority=50,
                prompt_section="core",
            )
        )


_register()
