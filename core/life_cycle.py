"""Cognitive Life Cycle — DRIFT's persistent 5-phase Wake -> Live -> Reflect -> Dream -> Integrate loop.

Connects EmotionalField (4-Axis Empathy Gauge), Dreamer (Self-Check & Reappraisal Gate),
and persistent SQLite state so DRIFT wakes grounded, learns from real interaction empathy
outcomes, catches and quarantines distressed dream thoughts, distills emotional lessons,
and carries calibrated stance policies across process restarts.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from drift.core.config import DATA_DIR
from drift.core.emotional_field import EmotionalField, EmpathyReading
from drift.core.plugins.dreamer import DreamAuditResult, Dreamer

logger = logging.getLogger("drift")

LIFE_CYCLE_DB = DATA_DIR / "life_cycle.db"


class LifePhase(StrEnum):
    WAKE = "wake"
    LIVE = "live"
    REFLECT = "reflect"
    DREAM = "dream"
    INTEGRATE = "integrate"


@dataclass
class LifeCycleState:
    phase: str = LifePhase.WAKE.value
    cycle_number: int = 1
    energy: float = 0.85
    tension: float = 0.15
    turns_in_cycle: int = 0
    quarantined_in_cycle: int = 0
    lessons_in_cycle: int = 0
    last_empathy_index: float = 0.75
    last_transition_at: str = field(default_factory=lambda: datetime.now().isoformat())
    active_lessons: list[str] = field(default_factory=list)


class LifeCycleManager:
    """Manages DRIFT's persistent 5-phase cognitive life cycle."""

    def __init__(
        self,
        *,
        db_path: Path | None = None,
        emotional_field: EmotionalField | None = None,
        dreamer: Dreamer | None = None,
    ) -> None:
        self.db_path = str(db_path or LIFE_CYCLE_DB)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.emotional_field = emotional_field or EmotionalField()
        self.dreamer = dreamer or Dreamer()
        self._init_db()
        self.state = self._load_state()
        self._reflection_queue: list[dict[str, Any]] = []
        self._pending_audits: list[DreamAuditResult] = []

    def _init_db(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS lifecycle_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS lifecycle_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_number INTEGER NOT NULL,
                    completed_at TEXT NOT NULL,
                    turns INTEGER NOT NULL,
                    mean_empathy REAL NOT NULL,
                    tension_before REAL NOT NULL,
                    tension_after REAL NOT NULL,
                    quarantined_count INTEGER NOT NULL,
                    lessons_extracted INTEGER NOT NULL,
                    summary TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def _load_state(self) -> LifeCycleState:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT value FROM lifecycle_state WHERE key = 'current'"
            ).fetchone()
        if row:
            try:
                data = json.loads(row[0])
                return LifeCycleState(
                    **{
                        k: v
                        for k, v in data.items()
                        if k in LifeCycleState.__dataclass_fields__
                    }
                )
            except (json.JSONDecodeError, TypeError):
                logger.debug("Failed to parse lifecycle_state; using fresh state")
        return LifeCycleState()

    def _save_state(self) -> None:
        self.state.last_transition_at = datetime.now().isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO lifecycle_state (key, value) VALUES ('current', ?)",
                (json.dumps(self.state.__dict__, ensure_ascii=True),),
            )
            conn.commit()

    # ── Phase 1: WAKE ──────────────────────────────────────────────────

    def wake(self) -> dict[str, Any]:
        """Boot and ground: load distilled lessons (never raw quarantined dreams)."""
        recent_lessons = self.dreamer.get_recent_lessons(limit=3)
        self.state.active_lessons = [str(row["lesson"]) for row in recent_lessons]
        self.state.phase = LifePhase.WAKE.value
        self.state.energy = max(self.state.energy, 0.75)
        self.state.turns_in_cycle = 0
        self.state.quarantined_in_cycle = 0
        self.state.lessons_in_cycle = 0
        self._reflection_queue.clear()
        self._pending_audits.clear()
        self._save_state()
        return self.snapshot()

    # ── Phase 2: LIVE ──────────────────────────────────────────────────

    def live_turn(
        self,
        *,
        user_emotion: str,
        user_intensity: float,
        context: str = "",
        prev_user_intensity: float | None = None,
        user_confirmed_read: bool | None = None,
        pedi_drift: float = 0.0,
        projection_rate: float = 0.0,
        repaired_rupture: bool = False,
    ) -> dict[str, Any]:
        """Process one active waking turn with EmotionalField + 4-axis Empathy Gauge."""
        self.state.phase = LifePhase.LIVE.value
        self.emotional_field.resonate(user_emotion, user_intensity, context=context)
        reading: EmpathyReading = self.emotional_field.evaluate_empathy(
            user_emotion=user_emotion,
            user_intensity=user_intensity,
            stance=self.emotional_field.state.stance,
            prev_user_intensity=prev_user_intensity,
            user_confirmed_read=user_confirmed_read,
            pedi_drift=pedi_drift,
            projection_rate=projection_rate,
            repaired_rupture=repaired_rupture,
            notes=context[:140],
        )

        self.state.turns_in_cycle += 1
        self.state.energy = max(0.10, round(self.state.energy - 0.04, 4))
        # High negative user intensity or low empathy nudges tension up slightly
        if (
            user_emotion in ("anxious", "angry", "stressed", "sad")
            and user_intensity > 0.7
        ):
            self.state.tension = min(1.0, round(self.state.tension + 0.08, 4))
        elif reading.composite >= 0.80:
            self.state.tension = max(0.05, round(self.state.tension - 0.03, 4))
        self.state.last_empathy_index = reading.composite

        # Queue notable turns for Reflect/Dream phase
        if reading.composite < 0.60:
            self._reflection_queue.append(
                {
                    "kind": "empathy_miss",
                    "emotion": user_emotion,
                    "stance": reading.stance,
                    "text": context[:200],
                }
            )
        elif self.state.tension > 0.65:
            self._reflection_queue.append(
                {
                    "kind": "high_tension",
                    "emotion": user_emotion,
                    "stance": reading.stance,
                    "text": context[:200],
                }
            )
        elif reading.composite >= 0.85:
            self._reflection_queue.append(
                {
                    "kind": "breakthrough",
                    "emotion": user_emotion,
                    "stance": reading.stance,
                    "text": context[:200],
                }
            )

        self._save_state()
        return {
            "phase": self.state.phase,
            "stance": self.emotional_field.state.stance,
            "bot_emotion": self.emotional_field.state.primary,
            "empathy": reading.to_dict(),
            "energy": self.state.energy,
            "tension": self.state.tension,
            "should_reflect": self.state.energy < 0.45
            or len(self._reflection_queue) >= 3,
        }

    # ── Phase 3: REFLECT ───────────────────────────────────────────────

    def reflect(self) -> dict[str, Any]:
        """Dusk cooldown: summarize queued empathy misses, tension spikes, and breakthroughs."""
        self.state.phase = LifePhase.REFLECT.value
        counts = {
            "empathy_miss": sum(
                1 for x in self._reflection_queue if x["kind"] == "empathy_miss"
            ),
            "high_tension": sum(
                1 for x in self._reflection_queue if x["kind"] == "high_tension"
            ),
            "breakthrough": sum(
                1 for x in self._reflection_queue if x["kind"] == "breakthrough"
            ),
        }
        self._save_state()
        return {
            "phase": self.state.phase,
            "queued_items": len(self._reflection_queue),
            "counts": counts,
        }

    # ── Phase 4: DREAM ─────────────────────────────────────────────────

    def dream(
        self,
        *,
        candidate_thoughts: list[str] | None = None,
        recent_memories: list[str] | None = None,
        shadow_depth: float = 0.0,
    ) -> dict[str, Any]:
        """Sleep & Self-Check: screen dreams, quarantine distress, extract lessons, restore energy."""
        self.state.phase = LifePhase.DREAM.value
        tension_before = self.state.tension
        thoughts = list(candidate_thoughts or [])
        if not thoughts and self._reflection_queue:
            thoughts = [
                f"{item['kind']} ({item['emotion']}): {item['text']}"
                for item in self._reflection_queue
                if item.get("text")
            ]

        audits: list[DreamAuditResult] = []
        for thought in thoughts:
            audit = self.dreamer.audit_dream_thought(
                thought,
                shadow_depth=shadow_depth,
                tension=self.state.tension,
                user_explicit_memories=recent_memories or [],
            )
            audits.append(audit)
            self._pending_audits.append(audit)
            if audit.quarantined:
                self.state.quarantined_in_cycle += 1
                self.state.lessons_in_cycle += 1

        # Sleep physiology: soften emotional field, lower tension, restore energy
        self.emotional_field.decay()
        self.state.tension = max(0.05, round(self.state.tension * 0.55, 4))
        self.state.energy = min(1.0, round(self.state.energy + 0.45, 4))
        self._save_state()

        return {
            "phase": self.state.phase,
            "tension_before": tension_before,
            "tension_after": self.state.tension,
            "energy_restored": self.state.energy,
            "audits": [a.to_dict() for a in audits],
            "quarantined_count": sum(1 for a in audits if a.quarantined),
            "lessons": [a.lesson for a in audits if a.quarantined],
        }

    # ── Phase 5: INTEGRATE ─────────────────────────────────────────────

    def integrate(self) -> dict[str, Any]:
        """Dawn growth: apply distilled lessons to EmotionalField, log cycle, advance to next Wake."""
        self.state.phase = LifePhase.INTEGRATE.value
        tension_before = self.state.tension
        applied_adjustments: list[dict[str, Any]] = []

        for audit in self._pending_audits:
            if audit.quarantined:
                emo_target = (
                    "angry"
                    if "rage" in audit.triggered_archetypes
                    else "anxious"
                    if "fear" in audit.triggered_archetypes
                    else "stressed"
                )
                new_weight = self.emotional_field.apply_lesson_adjustment(
                    emo_target, audit.preferred_stance, delta=0.10
                )
                applied_adjustments.append(
                    {
                        "emotion": emo_target,
                        "preferred_stance": audit.preferred_stance,
                        "new_weight": round(new_weight, 4),
                        "lesson": audit.lesson,
                    }
                )

        empathy_summary = self.emotional_field.get_empathy_summary(limit=20)
        completed_cycle = self.state.cycle_number
        summary_text = (
            f"Cycle #{completed_cycle}: turns={self.state.turns_in_cycle}, "
            f"empathy={empathy_summary['mean_composite']:.2f}, "
            f"quarantined={self.state.quarantined_in_cycle}, "
            f"lessons={self.state.lessons_in_cycle}"
        )

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO lifecycle_history (
                    cycle_number, completed_at, turns, mean_empathy,
                    tension_before, tension_after, quarantined_count,
                    lessons_extracted, summary
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    completed_cycle,
                    datetime.now().isoformat(),
                    self.state.turns_in_cycle,
                    float(empathy_summary["mean_composite"]),
                    tension_before,
                    self.state.tension,
                    self.state.quarantined_in_cycle,
                    self.state.lessons_in_cycle,
                    summary_text,
                ),
            )
            conn.commit()

        # Advance to next life cycle and wake cleanly
        self.state.cycle_number += 1
        self._save_state()
        next_wake = self.wake()
        return {
            "completed_cycle": completed_cycle,
            "summary": summary_text,
            "applied_adjustments": applied_adjustments,
            "empathy_summary": empathy_summary,
            "next_wake": next_wake,
        }

    def run_sleep_cycle(
        self,
        *,
        candidate_thoughts: list[str] | None = None,
        recent_memories: list[str] | None = None,
        shadow_depth: float = 0.0,
    ) -> dict[str, Any]:
        """Convenience helper executing Reflect -> Dream -> Integrate -> Wake."""
        ref = self.reflect()
        drm = self.dream(
            candidate_thoughts=candidate_thoughts,
            recent_memories=recent_memories,
            shadow_depth=shadow_depth,
        )
        integ = self.integrate()
        return {"reflect": ref, "dream": drm, "integrate": integ}

    def snapshot(self) -> dict[str, Any]:
        return {
            "phase": self.state.phase,
            "cycle_number": self.state.cycle_number,
            "energy": self.state.energy,
            "tension": self.state.tension,
            "turns_in_cycle": self.state.turns_in_cycle,
            "quarantined_in_cycle": self.state.quarantined_in_cycle,
            "lessons_in_cycle": self.state.lessons_in_cycle,
            "last_empathy_index": self.state.last_empathy_index,
            "active_lessons": self.state.active_lessons[:3],
            "empathy_summary": self.emotional_field.get_empathy_summary(limit=20),
            "total_quarantined_dreams": self.dreamer.get_quarantined_count(),
        }

    def cycle(self, context: Any) -> dict[str, Any]:
        """CognitiveArchitecture periodic loop hook."""
        minutes_idle = float(getattr(context, "minutes_since_interaction", 0.0) or 0.0)
        if minutes_idle >= 15.0 or self.state.energy < 0.30:
            return self.run_sleep_cycle()
        if minutes_idle >= 5.0 and self.state.phase == LifePhase.LIVE.value:
            return self.reflect()
        return self.snapshot()

    def format_prompt_snippet(self) -> str:
        """Concise waking life-cycle & distilled lesson context (never raw bad dreams)."""
        lines = [
            (
                f"COGNITIVE LIFE CYCLE: phase={self.state.phase.upper()} "
                f"| cycle=#{self.state.cycle_number} "
                f"| energy={self.state.energy:.0%} | tension={self.state.tension:.0%} "
                f"| empathy={self.state.last_empathy_index:.2f}"
            )
        ]
        if self.state.active_lessons:
            lines.append(f"  Carried lesson: {self.state.active_lessons[0][:180]}")
        return "\n".join(lines)


_life_cycle_instance: LifeCycleManager | None = None


def get_life_cycle() -> LifeCycleManager:
    global _life_cycle_instance
    if _life_cycle_instance is None:
        _life_cycle_instance = LifeCycleManager()
    return _life_cycle_instance


def _register() -> None:
    from drift.core.cognitive_architecture import (
        CognitiveArchitecture,
        CognitivePlugin,
    )

    arch = CognitiveArchitecture()
    existing = arch.get_plugin("life_cycle")
    if existing is not None:
        existing.bind_factory(get_life_cycle)
        return
    arch.register(
        CognitivePlugin(
            name="life_cycle",
            description="5-phase Cognitive Life Cycle (Wake -> Live -> Reflect -> Dream -> Integrate) with Empathy Gauge",
            module_path="drift.core.life_cycle",
            instance_factory=get_life_cycle,
            cycle_handler="cycle",
            cycle_frequency=3,
            cycle_condition="always",
            cycle_priority=48,
            prompt_formatter="format_prompt_snippet",
            prompt_priority=46,
            prompt_section="core",
            commands={
                "lifecycle_status": "snapshot",
                "lifecycle_sleep": "run_sleep_cycle",
                "lifecycle_wake": "wake",
            },
        )
    )


_register()
