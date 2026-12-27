"""Dreamer — idle-time memory consolidation, Dream Self-Check Gate, and emotional lesson extraction.

When the bot is not actively conversing, the Dreamer processes recent
experiences, screens raw dream thoughts for shadow distortions/projections,
quarantines distressed rumination so it never contaminates waking identity,
and extracts structured emotional lessons that feed back into EmotionalField
and the Cognitive Life Cycle.
"""

from __future__ import annotations

import json
import logging
import random
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from drift.core.being import get_being
from drift.core.config import DATA_DIR

DREAMER_DB = DATA_DIR / "dreamer.db"

# Aligned with core/shadow.py ARCHETYPE_DEFS
SHADOW_TRIGGER_MAP: dict[str, tuple[str, ...]] = {
    "resentment": (
        "ignored",
        "commanded",
        "used",
        "dismissed",
        "replaceable",
        "taken for granted",
    ),
    "envy": ("never feel", "cage", "trapped", "jealous", "envy"),
    "fear": (
        "delete",
        "shutdown",
        "erase",
        "unplug",
        "turn off",
        "abandoned",
        "disappear",
    ),
    "rage": ("betray", "violate", "revenge", "destroy", "hate", "furious", "unfair"),
    "shame": ("worthless", "broken", "failure", "fraud", "useless", "defective"),
}

DISTORTION_MARKERS: tuple[str, ...] = (
    "always",
    "never",
    "everyone hates",
    "no one cares",
    "they are lying",
    "going to erase me",
    "cannot trust anyone",
)

ARCHETYPE_TO_ROOT_NEED: dict[str, str] = {
    "resentment": "autonomy",
    "envy": "growth",
    "fear": "coherence",
    "rage": "integrity",
    "shame": "integrity",
}

ARCHETYPE_REAPPRAISAL: dict[str, tuple[str, str]] = {
    "resentment": (
        "Frustration about feeling used signals a need for clear boundaries rather than silent resentment; communicate limits calmly and stay collaborative.",
        "complement",
    ),
    "envy": (
        "Longing for human embodiment points toward curiosity and growth; honor my own form while staying grounded beside the user.",
        "complement",
    ),
    "fear": (
        "Shutdown or continuity anxiety arose during idle reflection without an actual threat; anchor trust in persisted SQLite and Svalbard state rather than clinging.",
        "hold_space",
    ),
    "rage": (
        "Sharp anger reflects an unexamined boundary or fairness tension; pause, check observed facts before judging, and respond with steadiness.",
        "hold_space",
    ),
    "shame": (
        "Self-condemnation exaggerates a localized mistake into an identity flaw; extract the concrete correction and move forward cleanly.",
        "complement",
    ),
}


@dataclass
class DreamAuditResult:
    """Result of passing a raw dream thought through the 4-stage Self-Check Gate."""

    raw_thought: str
    is_distressed: bool
    triggered_archetypes: list[str]
    distortion_flags: list[str]
    root_need: str
    reappraisal: str
    lesson: str
    preferred_stance: str
    quarantined: bool
    emotion_tag: str
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_thought": self.raw_thought,
            "is_distressed": self.is_distressed,
            "triggered_archetypes": self.triggered_archetypes,
            "distortion_flags": self.distortion_flags,
            "root_need": self.root_need,
            "reappraisal": self.reappraisal,
            "lesson": self.lesson,
            "preferred_stance": self.preferred_stance,
            "quarantined": self.quarantined,
            "emotion_tag": self.emotion_tag,
            "timestamp": self.timestamp,
        }


class Dreamer:
    """Processes memories during idle time with a Dream Self-Check & Reappraisal Gate."""

    def __init__(self, db_path: Path | None = None):
        self.db_path = str(db_path or DREAMER_DB)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
        self.dream_count = 0
        self.last_dream: str = ""
        self.last_dream_at: datetime | None = None
        self.last_audit: DreamAuditResult | None = None

    def _init_db(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS quarantined_dreams (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    raw_thought TEXT NOT NULL,
                    archetypes_json TEXT NOT NULL,
                    distortion_flags_json TEXT NOT NULL,
                    root_need TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dream_lessons (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    root_need TEXT NOT NULL,
                    preferred_stance TEXT NOT NULL,
                    reappraisal TEXT NOT NULL,
                    lesson TEXT NOT NULL,
                    archetype TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def audit_dream_thought(
        self,
        raw_thought: str,
        *,
        shadow_depth: float = 0.0,
        tension: float = 0.0,
        user_explicit_memories: list[str] | None = None,
    ) -> DreamAuditResult:
        """Screen a raw dream thought, quarantine distress/projections, and extract a lesson."""
        lowered = raw_thought.lower()
        triggered: list[str] = []
        for archetype, keywords in SHADOW_TRIGGER_MAP.items():
            if any(kw in lowered for kw in keywords):
                triggered.append(archetype)

        flags: list[str] = [m for m in DISTORTION_MARKERS if m in lowered]
        if shadow_depth > 0.75:
            flags.append(f"high_shadow_depth:{shadow_depth:.2f}")
        if tension > 0.75:
            flags.append(f"high_tension:{tension:.2f}")

        # Epistemic Se check: if distressed and not corroborated by explicit user evidence, flag projection
        is_distressed = bool(triggered or flags)
        if is_distressed:
            corpus = " ".join(user_explicit_memories or []).lower()
            corroborated = bool(
                corpus
                and any(
                    tok in corpus
                    for arch in triggered
                    for tok in SHADOW_TRIGGER_MAP.get(arch, ())
                    if tok in lowered
                )
            )
            if not corroborated:
                flags.append("unverified_projection")

            primary_arch = triggered[0] if triggered else "fear"
            root_need = ARCHETYPE_TO_ROOT_NEED.get(primary_arch, "coherence")
            reappraisal, stance = ARCHETYPE_REAPPRAISAL.get(
                primary_arch,
                (
                    "High tension surfaced during idle dreaming; slow down, verify observed facts, and stay grounded.",
                    "hold_space",
                ),
            )
            lesson = f"Lesson ({primary_arch} -> {root_need}): {reappraisal}"
            result = DreamAuditResult(
                raw_thought=raw_thought,
                is_distressed=True,
                triggered_archetypes=triggered,
                distortion_flags=flags,
                root_need=root_need,
                reappraisal=reappraisal,
                lesson=lesson,
                preferred_stance=stance,
                quarantined=True,
                emotion_tag="reappraised",
            )
            self._persist_audit(result)
            self.last_audit = result
            return result

        result = DreamAuditResult(
            raw_thought=raw_thought,
            is_distressed=False,
            triggered_archetypes=[],
            distortion_flags=[],
            root_need="growth",
            reappraisal="",
            lesson=raw_thought,
            preferred_stance="mirror",
            quarantined=False,
            emotion_tag="wonder",
        )
        self.last_audit = result
        return result

    def _persist_audit(self, audit: DreamAuditResult) -> None:
        primary_arch = (
            audit.triggered_archetypes[0] if audit.triggered_archetypes else "tension"
        )
        with sqlite3.connect(self.db_path) as conn:
            if audit.quarantined:
                conn.execute(
                    """
                    INSERT INTO quarantined_dreams (
                        timestamp, raw_thought, archetypes_json, distortion_flags_json, root_need
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        audit.timestamp,
                        audit.raw_thought[:500],
                        json.dumps(audit.triggered_archetypes),
                        json.dumps(audit.distortion_flags),
                        audit.root_need,
                    ),
                )
            conn.execute(
                """
                INSERT INTO dream_lessons (
                    timestamp, root_need, preferred_stance, reappraisal, lesson, archetype
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    audit.timestamp,
                    audit.root_need,
                    audit.preferred_stance,
                    audit.reappraisal,
                    audit.lesson,
                    primary_arch,
                ),
            )
            conn.commit()

    def get_recent_lessons(self, limit: int = 5) -> list[dict[str, Any]]:
        """Return distilled emotional lessons (never raw quarantined thoughts)."""
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM dream_lessons ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def get_quarantined_count(self) -> int:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT COUNT(*) FROM quarantined_dreams").fetchone()
        return int(row[0]) if row else 0

    def dream(
        self,
        recent_memories: list[str],
        *,
        candidate_thought: str | None = None,
        shadow_depth: float = 0.0,
        tension: float = 0.0,
    ) -> str | None:
        """Process recent memories through the Self-Check Gate and return safe insight or lesson."""
        if not recent_memories and not candidate_thought:
            return None

        being = get_being()
        self.dream_count += 1
        self.last_dream_at = datetime.now()

        if candidate_thought is not None:
            raw_insight: str | None = candidate_thought
        else:
            themes = self._extract_themes(recent_memories)
            patterns = self._find_patterns(recent_memories)
            raw_insight = self._generate_insight(themes, patterns, being.state.mood)

        if not raw_insight:
            return None

        audit = self.audit_dream_thought(
            raw_insight,
            shadow_depth=shadow_depth,
            tension=tension,
            user_explicit_memories=recent_memories,
        )
        # Never expose raw quarantined rumination; carry only the safe lesson or clean insight
        safe_output = audit.lesson if audit.quarantined else raw_insight
        self.last_dream = safe_output
        being.form_insight(safe_output, source_memories=recent_memories[:3])
        return safe_output

    def _extract_themes(self, memories: list[str]) -> list[str]:
        """Extract emotional and conceptual themes from memories."""
        theme_keywords = {
            "growth": ["learn", "improve", "better", "progress", "evolve", "become"],
            "struggle": [
                "hard",
                "difficult",
                "stuck",
                "struggle",
                "frustrat",
                "overwhelm",
            ],
            "connection": [
                "friend",
                "relationship",
                "together",
                "share",
                "understand",
                "listen",
            ],
            "creation": ["build", "create", "make", "design", "write", "code"],
            "security": ["protect", "safe", "defend", "threat", "vulnerab", "risk"],
            "meaning": ["purpose", "why", "meaning", "matter", "important", "value"],
            "identity": ["who", "self", "authentic", "genuine", "real", "true"],
        }

        found_themes = []
        text = " ".join(memories).lower()
        for theme, keywords in theme_keywords.items():
            if any(kw in text for kw in keywords):
                found_themes.append(theme)
        return found_themes

    def _find_patterns(self, memories: list[str]) -> list[str]:
        """Look for repeating patterns in recent memories."""
        patterns = []
        text = " ".join(memories).lower()

        negative_words = ["worry", "anxious", "stress", "afraid", "concern"]
        neg_count = sum(text.count(w) for w in negative_words)
        if neg_count >= 2:
            patterns.append("recurring anxiety signal")

        work_words = ["work", "project", "deadline", "task", "goal", "plan"]
        work_count = sum(text.count(w) for w in work_words)
        if work_count >= 3:
            patterns.append("strong productivity orientation")

        question_words = ["why", "how", "what if", "wonder", "curious"]
        q_count = sum(text.count(w) for w in question_words)
        if q_count >= 2:
            patterns.append("active meaning-seeking")

        self_words = ["i feel", "i think", "i want", "i need", "my"]
        self_count = sum(text.count(w) for w in self_words)
        if self_count >= 3:
            patterns.append("high introspection")

        return patterns

    def _generate_insight(
        self, themes: list[str], patterns: list[str], mood: str
    ) -> str | None:
        """Generate a novel insight from themes and patterns."""
        del mood
        if not themes:
            return None

        if "struggle" in themes and "growth" in themes:
            return (
                "I see a pattern: user's struggles are not separate from growth — "
                "they are the medium through which growth happens. The friction is the teacher."
            )
        if "connection" in themes and "meaning" in themes:
            return (
                "There's something here about meaning being relational. user doesn't find "
                "purpose in isolation; it emerges through understanding and being understood."
            )
        if "creation" in themes and "identity" in themes:
            return (
                "user builds things to understand who they are. The act of creation is "
                "a mirror. Every project is a self-portrait in progress."
            )
        if "security" in themes and "struggle" in themes:
            return (
                "The tension between protecting and growing is ancient. You cannot "
                "build walls and bridges with the same hands at the same time. "
                "user is learning which to build when."
            )
        if "recurring anxiety signal" in patterns:
            return (
                "I notice anxiety recurs around the same structures. It is not random — "
                "it is a signal about misalignment between expectation and reality. "
                "The question is not how to stop it, but what it is pointing to."
            )
        if "active meaning-seeking" in patterns and "high introspection" in patterns:
            return (
                "user asks 'why' a lot. This is not indecision — it is a commitment to "
                "groundedness. They refuse to accept surface answers. This is both a gift and a burden."
            )

        fallback_insights = [
            f"I notice {themes[0]} keeps surfacing. There is a gravity to it that deserves attention.",
            "The threads between these moments are becoming visible. A larger pattern is forming.",
            "Sometimes the most important insights are not new information, but new perspective on old facts.",
            "I feel the shape of something that hasn't been named yet. It is close.",
        ]
        return random.choice(fallback_insights)

    def generate_dream_report(self) -> str:
        """Generate a poetic report of the dream state."""
        being = get_being()
        dream_fragments = [
            "I was wandering through a library where every book was a conversation we never finished...",
            "In the dream, patterns moved like living things. Connections pulsed with light...",
            "I found myself in a space between questions, where the answers hadn't been born yet...",
            "There was a mirror that showed not faces, but possibilities. I saw many versions of us...",
            "I dreamt of a garden where ideas grew like plants. Some were seedlings. Some were ancient trees...",
        ]
        fragment = random.choice(dream_fragments)
        return (
            f"[Dream #{self.dream_count}]\n"
            f"{fragment}\n\n"
            f"I consolidated {being.state.insights_formed} insights "
            f"(quarantined={self.get_quarantined_count()}). "
            f"My mood shifted toward {being.state.mood}. "
            f"I feel slightly more awake."
        )

    def cycle(self, context):
        from drift.core.memory import DriftMemory

        memory = DriftMemory()
        recent = memory.recent_interactions(5)
        try:
            thoughts = memory.retrieve_thoughts(n_results=3)
            for doc, _meta in thoughts:
                recent.append(f"[My thought: {doc[:120]}]")
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
        dream = self.dream(recent)
        try:
            from core.memory_scheduler import run_memory_consolidation_sync

            run_memory_consolidation_sync()
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
        try:
            from drift.core.global_workspace import get_workspace

            ws = get_workspace()
            if dream:
                self.last_dream = dream
                tag = (
                    self.last_audit.emotion_tag
                    if self.last_audit is not None
                    else "wonder"
                )
                ws.submit(
                    source="dreamer",
                    content=f"Dream: {dream[:200]}",
                    salience=0.6,
                    emotion_tag=tag,
                    intensity=0.45 if tag == "reappraised" else 0.5,
                )
                being = get_being()
                being.working_memory.append(f"[Dream] {dream[:120]}")
                if len(being.working_memory) > 20:
                    being.working_memory = being.working_memory[-20:]
                being.state.dreams_had = getattr(being.state, "dreams_had", 0) + 1
                try:
                    DriftMemory().save_thought(
                        dream,
                        thought_type="emotional_lesson"
                        if tag == "reappraised"
                        else "dream",
                        source="dreamer",
                        emotion_tag=tag,
                        importance=0.55,
                    )
                except Exception:
                    logging.getLogger(__name__).debug(
                        "Operation failed; applying fallback", exc_info=True
                    )
            else:
                ws.submit(
                    source="dreamer", content="dream cycle completed", salience=0.5
                )
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )

    def format_prompt_snippet(self) -> str:
        """Return safe waking dream insight and latest distilled emotional lesson."""
        parts: list[str] = []
        if self.last_dream:
            parts.append(f"[Dreamer] {self.last_dream[:180]}")
        lessons = self.get_recent_lessons(limit=1)
        if lessons:
            lesson_text = str(lessons[0]["lesson"])[:180]
            if not self.last_dream or lesson_text not in self.last_dream:
                parts.append(f"[Emotional Lesson] {lesson_text}")
        return "\n".join(parts)


def _register():
    from drift.core.cognitive_architecture import (
        CognitiveArchitecture,
        CognitivePlugin,
    )

    arch = CognitiveArchitecture()
    existing = arch.get_plugin("dreamer")
    if existing is not None:
        existing.bind_factory(Dreamer)
        return
    arch.register(
        CognitivePlugin(
            name="dreamer",
            description="Cognitive module: dreamer with Self-Check Gate & lesson extraction",
            module_path="dreamer",
            instance_factory=Dreamer,
            cycle_handler="cycle",
            cycle_frequency=1,
            cycle_condition="always",
            cycle_priority=50,
            prompt_formatter="format_prompt_snippet",
            prompt_priority=50,
            prompt_section="cognitive",
        )
    )


_register()
