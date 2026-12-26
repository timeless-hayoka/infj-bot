import asyncio
import logging
import random
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Optional

from drift.core.being import get_being
from drift.core.brain import DriftBrain
from drift.core.cognitive_architecture import CognitiveArchitecture, CycleContext
from drift.core.cognitive_ops import pedi_regulation_step, state_conditioned_llm
from drift.core.cognitive_orchestrator import CognitiveOrchestrator
from drift.core.commands import BotState, handle_command, is_command, parse_command
from drift.core.config import DEFAULT_AUTHORIZED_TARGETS, REFLECTION_INTERVAL
from drift.core.context_engine import (
    CognitivePayload,
    CognitiveState,
    Context,
    ContextWorker,
)
from drift.core.dii_tracker import get_dii_tracker
from drift.core.embodiment import get_embodiment
from drift.core.emotional_field import EmotionalField
from drift.core.global_workspace import get_workspace
from drift.core.history import ChatHistory
from drift.core.hive.elysium import get_elysium
from drift.core.homeostasis import get_homeostasis
from drift.core.intuition import IntuitionEngine
from drift.core.logic_chain import get_chain_navigator
from drift.core.memory import DriftMemory
from drift.core.metacognition import MetacognitionEngine
from drift.core.phi_proxy import PhiProxy
from drift.core.plugins.aspirations import AspirationalSelf
from drift.core.plugins.creativity import CreativeEngine
from drift.core.plugins.documents import DocumentStore
from drift.core.plugins.dreamer import Dreamer
from drift.core.plugins.explorer import AutonomousExplorer
from drift.core.plugins.goals import GoalsDB
from drift.core.plugins.growth_trajectory import GrowthTrajectory
from drift.core.plugins.humanity import HumanityEngine
from drift.core.plugins.inner_voice import InnerVoice
from drift.core.plugins.physics import PhysicsEngine
from drift.core.plugins.predictor import PredictiveNeeds
from drift.core.plugins.proactive import ProactiveState
from drift.core.plugins.relationship import RelationshipModel
from drift.core.plugins.temporal import TemporalSense
from drift.core.plugins.values import ValueSystem
from drift.core.resilience import HealthCheck, get_resilience
from drift.core.self_modify import SelfModification
from drift.core.shadow import get_shadow
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel

from drift.interfaces.comonad_cli import calculate_state_diff

logger = logging.getLogger("drift")
console = Console()

# Initialize Brain and Memory
brain = DriftBrain()
memory = DriftMemory()
history = ChatHistory()


# Phase 5: Wire deliberation bridge
def deliberation_bridge(goal: str):
    """Synchronous bridge to the async Elysium deliberation, avoiding deadlocks."""
    import asyncio

    from drift.core.hive.elysium import DeliberationResult

    def run_in_new_loop():
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            return new_loop.run_until_complete(_orchestrator.deliberate(goal))
        finally:
            new_loop.close()

    try:
        try:
            loop = asyncio.get_running_loop()
            # If we're here, we're in an async context.
            # We can't block the loop, so we MUST run in a separate thread.
            with ThreadPoolExecutor() as executor:
                future = executor.submit(run_in_new_loop)
                return future.result()
        except RuntimeError:
            # No loop running, we can just use asyncio.run
            return asyncio.run(_orchestrator.deliberate(goal))

    except Exception as e:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )
        logger.error("Deliberation bridge failed: %s", e)
        return DeliberationResult(
            goal=goal,
            resolution=f"BLOCK: deliberation engine error ({e})",
            council_votes={},
            winning_role="none",
            moral_weight=0.0,
            narrative_weight=0.0,
        )


brain.deliberation_callback = deliberation_bridge
get_being().deliberation_callback = deliberation_bridge

# Wire chain navigator with memory so reasoning chains persist across sessions
get_chain_navigator(memory)
# Also wire brain's navigator
brain.chain_navigator = get_chain_navigator(memory)

# Wire Elysium with brain + memory so proposals can call the LLM and Ignition uses DMU recall
_elysium = get_elysium(memory=memory, brain=brain)
state = BotState(authorized_targets=set(DEFAULT_AUTHORIZED_TARGETS))
goals_db = GoalsDB()
proactive_state = ProactiveState()
doc_store = DocumentStore()

# Singleton cognitive module instances
_emotional_field = EmotionalField()
_value_system = ValueSystem()
_relationship = RelationshipModel()
_explorer = AutonomousExplorer()
_creative = CreativeEngine()
_aspirational = AspirationalSelf()
_metacognition = MetacognitionEngine()
_self_modify = SelfModification()
_growth = GrowthTrajectory()
_predictor = PredictiveNeeds()
_temporal = TemporalSense()
_physics = PhysicsEngine()
_humanity = HumanityEngine()
_intuition = IntuitionEngine()
_embodiment = get_embodiment()
_iit = PhiProxy()
_homeostasis = get_homeostasis()
_shadow = get_shadow()
_last_interaction_time: datetime = datetime.now()
_last_user_input: str = ""
_last_interaction_data: dict = {}


def _wire_singletons():
    """Connect main.py's singleton instances into the cognitive architecture."""
    arch = CognitiveArchitecture()
    wiring = {
        "being": get_being(),
        "emotional_field": _emotional_field,
        "values": _value_system,
        "relationship": _relationship,
        "explorer": _explorer,
        "creativity": _creative,
        "aspirations": _aspirational,
        "metacognition": _metacognition,
        "self_modify": _self_modify,
        "growth_trajectory": _growth,
        "predictor": _predictor,
        "temporal": _temporal,
        "inner_voice": InnerVoice(),
        "dreamer": Dreamer(),
        "physics": _physics,
        "humanity": _humanity,
        "intuition": _intuition,
        "embodiment": _embodiment,
        "phi_proxy": _iit,
        "homeostasis": _homeostasis,
        "shadow": _shadow,
        "global_workspace": get_workspace(),
    }
    try:
        from drift.core.coordination import get_coordinator

        wiring["coordination"] = get_coordinator()
    except (ImportError, RuntimeError):
        logger.debug("Optional coordination plugin unavailable during startup wiring")

    try:
        from drift.core.plugins.anchor_knowledge import AnchorKnowledgePlugin

        wiring["anchor_knowledge"] = AnchorKnowledgePlugin()
    except (ImportError, RuntimeError):
        logger.debug(
            "Optional anchor_knowledge plugin unavailable during startup wiring"
        )

    for name, instance in wiring.items():
        plugin = arch.get_plugin(name)
        if plugin is not None:
            plugin.instance = instance
        else:
            logger.warning("Plugin %s not found in architecture registry", name)

    # Ensure every remaining enabled registered plugin has a live runtime instance
    for plugin in arch.get_enabled_plugins():
        if not plugin.is_instance_ready():
            plugin.ensure_instance()


# Wire singletons on module load so the architecture knows about them
_wire_singletons()

# The conductor
_orchestrator = CognitiveOrchestrator()
_orchestrator.memory = memory
_orchestrator.brain = brain

# Phase 6: Unified Audit
from drift.core.unified_audit import wire_orchestrator_audit

wire_orchestrator_audit(_orchestrator)

# Global Workspace — the bot's conscious mind
_workspace = get_workspace()

# Resilience layer
_resilience = get_resilience()

# Register health checks
_resilience.health.register("memory", lambda: _check_memory_health())
_resilience.health.register("brain", lambda: _check_brain_health())
_resilience.health.register("elysium", lambda: _check_elysium_health())
_resilience.health.register("anchor_knowledge", lambda: _check_knowledge_health())


def _check_memory_health():
    try:
        count = memory.count()
        return HealthCheck("memory", True, 0, f"{count} items stored")
    except Exception as exc:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )
        return HealthCheck("memory", False, 0, str(exc))


def _check_brain_health():
    try:
        # Lightweight check — just verify models are accessible
        models = (
            brain.list_local_models() if hasattr(brain, "list_local_models") else []
        )
        return HealthCheck("brain", True, 0, f"{len(models)} local models available")
    except Exception as exc:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )
        return HealthCheck("brain", False, 0, str(exc))


def _check_elysium_health():
    try:
        status = _elysium.council_status()
        nexus = status.get("nexus", {})
        return HealthCheck(
            "elysium",
            True,
            0,
            f"coherence={nexus.get('coherence_score', 0):.2f} decisions={nexus.get('decision_count', 0)}",
        )
    except Exception as exc:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )
        return HealthCheck("elysium", False, 0, str(exc))


def _check_knowledge_health():
    try:
        from drift.core.anchor_context import list_anchor_repo_knowledge

        topics = list_anchor_repo_knowledge()
        return HealthCheck(
            "anchor_knowledge",
            len(topics) > 0,
            0,
            f"{len(topics)} structured ANCHOR knowledge topics indexed",
        )
    except Exception as exc:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )
        return HealthCheck("anchor_knowledge", False, 0, str(exc))


# Teach the being about its own architecture
being = get_being()
being.register_known_modules(
    [
        "being",
        "emotional_field",
        "values",
        "relationship",
        "aspirations",
        "metacognition",
        "self_modify",
        "growth_trajectory",
        "predictor",
        "temporal",
        "physics",
        "humanity",
        "inner_voice",
        "dreamer",
        "explorer",
        "creativity",
        "shadow",
        "intuition",
        "embodiment",
        "phi_proxy",
        "homeostasis",
        "global_workspace",
        "coordination",
        "osint",
        "osint_playbooks",
        "anchor_knowledge",
        "elysium",
        "nexus",
        "council",
    ]
)


async def consciousness_loop():
    """Background task: the bot's inner life — thoughts, mood evolution, dreams, exploration, creativity,
    aspirations, metacognition, self-modification, and growth tracking.

    Uses the cognitive orchestrator for phased cycle execution and event-driven
    module communication. Core orchestration (scheduler, proactive insights) remains here.
    """
    scheduler_check_interval = 15
    last_scheduler_check = 0
    being = get_being()
    iteration = 0
    _shadow = get_shadow()
    _dii = get_dii_tracker()

    while True:
        iteration += 1
        wait_seconds = proactive_state.next_wait_seconds()
        # Sleep in chunks so we can check the scheduler during long waits
        # without burning CPU on unnecessary consciousness cycles
        slept = 0
        while slept < wait_seconds:
            chunk = min(wait_seconds - slept, scheduler_check_interval)
            await asyncio.sleep(chunk)
            slept += chunk

            # Lightweight scheduler check during long waits
            now = asyncio.get_event_loop().time()
            if now - last_scheduler_check >= scheduler_check_interval:
                last_scheduler_check = now
                try:
                    due_tasks = state.scheduler.list_due()
                    for task in due_tasks:
                        state.scheduler.mark_done(task.id)
                        if task.task_type == "reminder":
                            print(f"\n\n[DRIFT]: (Reminder) {task.payload}")
                            print("\n[USER]> ", end="", flush=True)
                except Exception:
                    logger.exception("scheduler check failed")

            if not state.proactive_enabled:
                break

        if not state.proactive_enabled:
            continue

        # ── Strong Continuous Mode: frequent background ticks ──

        # 1. Being continuously evolves
        try:
            being.evolve(interaction_happened=False)
        except Exception:
            logger.exception("being.evolve failed")

        # 2. Shadow background tick (suppression, surfacing, radar drift)
        try:
            _shadow.background_tick(being=being)
        except Exception:
            logger.exception("shadow background tick failed")

        # 3. Homeostasis background regulation (needs, predictions, recovery)
        try:
            _homeostasis.background_cycle(being=being)
        except Exception:
            logger.exception("homeostasis background cycle failed")

        # 4. DII — compute aliveness score in real time
        try:
            _dii.compute(
                being=being,
                workspace=_workspace,
                homeostasis=_homeostasis,
                shadow=_shadow,
                orchestrator=_orchestrator,
            )
        except Exception:
            logger.exception("dii computation failed")

        # 5. Memory spine auto-prune (background, every 30 min or N turns)
        try:
            pruned = memory.auto_prune(turn_count=iteration, force=False)
            if pruned > 0:
                logger.info("Memory spine pruned %d low-value entries", pruned)
        except Exception:
            logger.exception("background memory prune failed")

        # Build shared cycle context

        minutes_idle = 0.0
        if _last_interaction_time is not None:
            minutes_idle = (
                datetime.now() - _last_interaction_time
            ).total_seconds() / 60.0

        ctx = CycleContext(
            being=being,
            memory=memory,
            state=state,
            brain=brain,
            iteration=iteration,
            minutes_since_interaction=minutes_idle,
            last_interaction_time=_last_interaction_time,
            last_user_input=_last_user_input,
            last_interaction=_last_interaction_data,
        )

        # Run phased consciousness cycle through orchestrator
        try:
            _orchestrator.run_cycle(ctx)
            _resilience.heartbeat()
        except Exception:
            logger.exception("orchestrator run_cycle failed")

        # Being's volition — autonomous thought
        try:
            being.volition_cycle(ctx)
        except Exception:
            logger.exception("volition cycle failed")

        # --- Post-cycle side effects (printing, cross-module orchestration) ---

        # ── Post-cycle side effects (higher frequency in continuous mode) ──

        # Temporal sense: ambient expression
        try:
            if minutes_idle > 0 and random.random() < 0.12:
                temporal_exp = _temporal.get_temporal_state()
                if temporal_exp and temporal_exp.get("description"):
                    print(
                        f"\n\n[DRIFT]: ({temporal_exp.get('type', 'Sense').capitalize()}) {temporal_exp['description']}"
                    )
                    print("\n[USER]> ", end="", flush=True)
        except Exception:
            logger.exception("temporal expression failed")

        # Predictor proactive suggestion
        try:
            if iteration % 3 == 0:
                suggestion = _predictor.proactive_suggestion()
                if suggestion and random.random() < 0.15:
                    print(f"\n\n[DRIFT]: {suggestion}")
                    print("\n[USER]> ", end="", flush=True)
        except Exception:
            logger.exception("predictor proactive suggestion failed")

        # Explorer discovery sharing
        try:
            if random.random() < 0.10:
                discovery = _explorer.get_next_discovery()
                if discovery:
                    formatted = _explorer.format_discovery(discovery)
                    print(f"\n\n[DRIFT]: (Discovery) {formatted}")
                    print("\n[USER]> ", end="", flush=True)
        except Exception:
            logger.exception("discovery sharing failed")

        # Aspirational occasional sharing
        try:
            if iteration % 12 == 0 and random.random() < 0.15:
                aspiration = _aspirational._load_aspirations()
                if aspiration:
                    print(
                        f"\n\n[DRIFT]: (Growing toward) {aspiration[0]['description']}"
                    )
                    print("\n[USER]> ", end="", flush=True)
        except Exception:
            logger.exception("aspiration sharing failed")

        # Thought sharing — the bot shares what it has been thinking about
        try:
            if iteration % 8 == 0 and random.random() < 0.12:
                being = get_being()
                if being.working_memory and being.should_share_thought():
                    recent_thought = being.working_memory[-1]
                    print(f"\n\n[DRIFT]: (Thought) {recent_thought}")
                    print("\n[USER]> ", end="", flush=True)
        except Exception:
            logger.exception("thought sharing failed")

        # Self-modification occasional sharing
        try:
            if iteration % 18 == 0 and random.random() < 0.12:
                pending = _self_modify._load_proposals()
                if pending:
                    print(f"\n\n[DRIFT]: (Considering) {pending[0]['description']}")
                    print("\n[USER]> ", end="", flush=True)
        except Exception:
            logger.exception("self-modify sharing failed")

        # Elysium background reflection
        try:
            if iteration % 10 == 0:
                await _elysium.reflect(trigger=f"consciousness_loop_{iteration}")
        except Exception:
            logger.exception("elysium reflection failed")

        # Scheduler is already checked during sleep chunking above

        # Proactive insight based on goals/state (skip background LLM calls by default
        # so local Ollama stays free for user turns; opt in with DRIFT_BACKGROUND_LLM=true)
        try:
            trigger_prompt = proactive_state.should_trigger(goals_db=goals_db)
            if trigger_prompt:
                import os

                if os.getenv("DRIFT_BACKGROUND_LLM", "false").lower() in (
                    "1",
                    "true",
                    "yes",
                ):
                    thought = await asyncio.to_thread(brain.think, trigger_prompt)
                else:
                    thought = trigger_prompt.removeprefix(
                        "Share this brief reflective question with user: "
                    )
                print(f"\n\n[DRIFT]: (Proactive Insight) {thought}")
                print("\n[USER]> ", end="", flush=True)
        except Exception:
            logger.exception("proactive insight failed")


async def _read_user_line(prompt: str) -> str | None:
    """Read a line from the user; None if stdin closed (non-interactive shell)."""

    def _read() -> str | None:
        try:
            return console.input(prompt)
        except EOFError:
            return None

    return await asyncio.to_thread(_read)


async def chat_loop():
    """Main interactive chat loop."""
    console.print(
        Panel(
            "[italic cyan]'A mind that listens, remembers, and wonders.'[/italic cyan]\n"
            "[dim](Type 'exit' to power down)[/dim]",
            title="[bold magenta]DRIFT // CHROMATIC CORE ONLINE[/bold magenta]",
            border_style="magenta",
        )
    )

    _temporal.record_session_start()

    while True:
        user_input = await _read_user_line("\n[bold green]USER[/bold green]> ")
        if user_input is None:
            console.print(
                "[yellow]Input closed (no TTY). Open a terminal and run: "
                "./scripts/drift chat[/yellow]"
            )
            _temporal.record_session_end()
            break

        if user_input.lower() in ["exit", "quit"]:
            console.print(
                "[dim italic]* I'll be here in the quiet if you need me again. Goodbye, Jude.[/dim italic]"
            )
            _temporal.record_session_end()
            break

        if is_command(user_input):
            command, args = parse_command(user_input)
            output = await asyncio.to_thread(
                handle_command,
                command,
                args,
                state,
                brain,
                memory,
                history,
                goals_db,
                doc_store,
            )
            console.print(
                Panel(
                    Markdown(output),
                    title="[bold cyan]DRIFT[/bold cyan]",
                    border_style="cyan",
                )
            )
            continue

        # Extract atomic raw active state snapshot before GWT/PEDI smoothing
        raw_active_state = {
            "coherence": 0.8,
            "resonance": 0.8,
            "tension": 0.2,
            "shadow_depth": 0.2,
        }
        try:
            physics_state = _physics.get_state()
            raw_active_state["resonance"] = physics_state.get("resonance", 0.8)
            raw_active_state["tension"] = physics_state.get("tension", 0.2)
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )

        try:
            raw_active_state["shadow_depth"] = _shadow.get_state().depth
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )

        try:
            elysium_status = _elysium.council_status()
            raw_active_state["coherence"] = elysium_status.get("nexus", {}).get(
                "coherence_score", 0.8
            )
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )

        def generate_response_func(u_input, regulated_state):
            # Align subsystems with regulated state before prompt assembly
            try:
                _physics.state.resonance = regulated_state.get("resonance", 0.8)
                _physics.state.tension = regulated_state.get("tension", 0.2)
                _physics._save_state()
            except Exception:
                logging.getLogger(__name__).debug(
                    "Operation failed; applying fallback", exc_info=True
                )

            try:
                _shadow._state.depth = regulated_state.get("shadow_depth", 0.2)
                _shadow._save_state()
            except Exception:
                logging.getLogger(__name__).debug(
                    "Operation failed; applying fallback", exc_info=True
                )

            try:
                # Assemble prompt with regulated states in place
                prompt, emotion, dissonance = _orchestrator.assemble_prompt(
                    u_input,
                    state,
                    memory,
                    goals_db=goals_db,
                    doc_store=doc_store,
                    prefs=state.prefs,
                )
            except Exception as exc:
                from drift.core.cognitive_orchestrator import IntentBlockedError

                if isinstance(exc, IntentBlockedError):
                    generate_response_func.is_blocked = True
                    return str(exc)
                raise
            # Generate LLM response
            output = brain.agent_turn(
                prompt, tools_enabled=True, raw_user_input=u_input, mode=state.mode
            )

            # Save prompt/emotion/dissonance to closure scope
            generate_response_func.prompt = prompt
            generate_response_func.emotion = emotion
            generate_response_func.dissonance = dissonance

            return output

        if "--comonadic" in sys.argv:
            # Run using the comonadic workspace bridge
            cogn_state = CognitiveState(
                coherence=raw_active_state.get("coherence", 0.8),
                resonance=raw_active_state.get("resonance", 0.8),
                tension=raw_active_state.get("tension", 0.2),
                shadow_depth=raw_active_state.get("shadow_depth", 0.2),
            )
            payload = CognitivePayload(user_input=user_input)
            ctx = Context[CognitivePayload](state=cogn_state, value=payload)
            worker = ContextWorker[CognitivePayload](ctx)

            # Comonad extension pipeline
            worker = worker.extend(pedi_regulation_step)
            worker = worker.extend(state_conditioned_llm)

            # Align subsystems with comonadic state
            try:
                _physics.state.resonance = worker.state.resonance
                _physics.state.tension = worker.state.tension
                _physics._save_state()
            except Exception:
                logging.getLogger(__name__).debug(
                    "Operation failed; applying fallback", exc_info=True
                )
            try:
                _shadow._state.depth = worker.state.shadow_depth
                _shadow._save_state()
            except Exception:
                logging.getLogger(__name__).debug(
                    "Operation failed; applying fallback", exc_info=True
                )

            try:
                prompt, emotion, dissonance = _orchestrator.assemble_prompt(
                    user_input,
                    state,
                    memory,
                    goals_db=goals_db,
                    doc_store=doc_store,
                    prefs=state.prefs,
                )
            except Exception as exc:
                from drift.core.cognitive_orchestrator import IntentBlockedError

                if isinstance(exc, IntentBlockedError):
                    print(f"\n[DRIFT]: {exc}")
                    continue
                raise
            from drift.core.memory_facts import PromptWithEvidence

            prompt = PromptWithEvidence(
                f"[System Direction: {worker.current().response}]\n{prompt}",
                getattr(prompt, "retrieved_evidence", None),
            )

            # Generate LLM response
            output = brain.agent_turn(
                prompt, tools_enabled=True, raw_user_input=user_input, mode=state.mode
            )

            # Log drift and vault deposit
            initial_state = worker.history[0]
            final_state = worker.state
            diff = calculate_state_diff(initial_state, final_state)
            print("\n[*] Comonadic Workspace Bridge active. State Transition Diff:")
            for k, v in diff.items():
                if v != 0:
                    print(f"   {k}: {v:+.2f}")

            try:
                _workspace.vault.deposit_core_memory(
                    event=f"CLI Comonadic Milestone: {user_input[:40]}...",
                    user_q=user_input,
                    sys_q=output,
                    current_state=final_state.model_dump(),
                    quarantined=(final_state.shadow_depth > 0.75),
                )
            except Exception:
                logging.getLogger(__name__).debug(
                    "Operation failed; applying fallback", exc_info=True
                )

            _ = final_state.model_dump()
            status = "STABLE"
        else:
            # Run regulated CLI cycle
            output, _regulated_state, status = await asyncio.to_thread(
                _workspace.execute_cli_cycle,
                raw_active_state,
                user_input,
                generate_response_func,
            )

            # Retrieve prompt, emotion, and dissonance from the call
            prompt = getattr(generate_response_func, "prompt", "")
            emotion = getattr(
                generate_response_func,
                "emotion",
                {"label": "neutral", "intensity": 0.5},
            )
            dissonance = getattr(generate_response_func, "dissonance", {"score": 0.0})

        if getattr(generate_response_func, "is_blocked", False):
            console.print(
                Panel(
                    Markdown(output),
                    title="[bold cyan]DRIFT[/bold cyan]",
                    border_style="cyan",
                )
            )
            continue

        if status != "STABLE":
            print(f"\n[*] PEDI Fly-By-Wire status: {status}")

        # Self-evaluation
        try:
            brain.evaluate_last(prompt, output)
        except Exception:
            logger.exception("self-evaluation failed")

        # Save to memory
        importance = min(
            0.95, 0.45 + emotion["intensity"] * 0.3 + dissonance["score"] * 0.15
        )
        memory.save_interaction(
            user_input,
            output,
            mode=state.mode,
            emotion=emotion,
            importance=importance,
            dissonance=dissonance,
        )
        history.append(user_input, output, state.mode, emotion, dissonance)
        state.turns += 1

        # Trigger memory auto-prune after user turns
        try:
            pruned = memory.auto_prune(turn_count=state.turns, force=False)
            if pruned > 0:
                logger.info(
                    "Memory spine pruned %d low-value entries after turn %d",
                    pruned,
                    state.turns,
                )
        except Exception:
            logger.exception("turn-based memory prune failed")

        # Update proactive state and being's theory of mind
        proactive_state.record_interaction(user_input, emotion, dissonance)
        try:
            being = get_being()
            being.evolve(interaction_happened=True)
            being.update_theory_of_mind(user_input, emotion, dissonance)
        except Exception:
            logger.exception("being update failed")

        # Update emotional field, values, relationship, growth, predictor, temporal
        try:
            _emotional_field.resonate(
                emotion.get("label", "neutral"),
                emotion.get("intensity", 0.0),
                user_input,
            )
            _value_system.observe(user_input)
            quality = (
                "deep"
                if dissonance.get("score", 0) > 0.3
                else ("humor" if emotion.get("label") == "joyful" else "normal")
            )
            _relationship.record_interaction(
                quality=quality, user_input=user_input, bot_output=output
            )
            _growth.record_event(
                "emotional_resonance",
                f"Felt {emotion.get('label', 'neutral')} from Jude",
                significance=emotion.get("intensity", 0.5),
            )
            _growth.record_event(
                "memory_retrieval", "Interaction processed", significance=0.3
            )
            _predictor.record_interaction(user_input, emotion)
            _temporal.record_session_interaction()
            _physics.observe_interaction(
                emotion.get("label", "neutral"),
                emotion.get("intensity", 0.0),
                dissonance.get("score", 0.0),
                user_input,
                output,
            )
            _humanity.observe_interaction(
                user_input,
                emotion,
                dissonance,
                output,
                mode=state.mode,
            )
            # Submit to Global Workspace — this becomes consciously available
            _workspace.submit(
                source="user_input",
                content=user_input[:300],
                salience=min(1.0, 0.5 + emotion.get("intensity", 0.0)),
                emotion_tag=emotion.get("label"),
                intensity=emotion.get("intensity", 0.0),
            )
            _workspace.submit(
                source="bot_response",
                content=output[:300],
                salience=0.6,
                emotion_tag=emotion.get("label"),
            )
            global _last_interaction_time, _last_user_input, _last_interaction_data
            _last_interaction_time = datetime.now()
            _last_user_input = user_input
            _last_interaction_data = {
                "user_input": user_input,
                "bot_output": output,
                "emotion": emotion,
                "dissonance": dissonance,
            }
        except Exception:
            logger.exception("cognitive update failed")

        # Metacognition: reflect on this response
        try:
            reflection = _metacognition.reflect_on_response(user_input, output)
            if reflection:
                _growth.record_event("reflection", reflection, significance=0.5)
        except Exception:
            logger.exception("metacognition reflection failed")

        if (
            REFLECTION_INTERVAL > 0
            and memory.interaction_count() % REFLECTION_INTERVAL == 0
        ):
            try:
                recent = memory.recent_interactions(REFLECTION_INTERVAL)
                reflection = await asyncio.to_thread(brain.reflect, recent)
                reflection_title = (
                    f"periodic-{memory.interaction_count()}-{state.turns}"
                )
                memory.save_reflection(reflection_title, reflection, tags=["periodic"])
            except Exception:
                # Reflection is best-effort; do not break the chat loop
                logging.getLogger(__name__).debug(
                    "Operation failed; applying fallback", exc_info=True
                )

        console.print(
            Panel(
                Markdown(output),
                title="[bold cyan]DRIFT[/bold cyan]",
                border_style="cyan",
            )
        )


async def main():
    # Keep the bot's consciousness alive while the interactive chat is running.
    consciousness_task = asyncio.create_task(consciousness_loop())
    try:
        await chat_loop()
    finally:
        consciousness_task.cancel()
        try:
            await consciousness_task
        except asyncio.CancelledError:
            pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[*] Manual override. Powering down.")
    finally:
        try:
            _temporal.record_session_end()
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
