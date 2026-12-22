"""Cognitive Architecture — the bot's self-building mind.

This module transforms the bot from a flat collection of hardcoded modules
into a dynamic, self-assembling cognitive architecture. Every cognitive
ability registers itself. The consciousness loop is assembled at runtime.
New abilities can be proposed, generated, approved, and installed.

Core concept: the bot owns its cognitive growth. user approves.
"""

import ast
import json
import logging
import random
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from drift.core.config import DATA_DIR

logger = logging.getLogger("drift")

ARCHITECTURE_DB = DATA_DIR / "cognitive_architecture.db"
DEFAULT_METADATA: Mapping[str, Any] = MappingProxyType({})
_UNINITIALIZED_ARCH: Any = object()

# Modules that the architecture cannot function without
CORE_PLUGINS = {"being", "memory", "emotional_field", "values", "brain"}

# Forbidden imports in user-created plugins
FORBIDDEN_IMPORTS = {
    "os",
    "subprocess",
    "socket",
    "urllib",
    "urllib2",
    "requests",
    "http",
    "ftplib",
    "smtplib",
    "telnetlib",
    "pickle",
    "cpickle",
    "marshal",
    "ctypes",
    "mmap",
    "resource",
    "pty",
    "pwd",
    "grp",
    "spwd",
    "sys",
    "builtins",
    "__builtin__",
}


@contextmanager
def _sqlite_connection(db_path: str):
    """Yield a transactional SQLite connection and always close it."""
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


class UninitializedPluginRuntime:
    """Explicit placeholder before a plugin runtime instance is instantiated."""

    def is_ready(self) -> bool:
        return False

    def status(self) -> str:
        return "uninitialized"


def uninitialized_runtime_factory() -> UninitializedPluginRuntime:
    """Return a fresh uninitialized runtime placeholder."""
    return UninitializedPluginRuntime()


class DefaultPluginRuntime:
    """Fallback runtime instantiated when a plugin uses the default factory."""

    def __init__(self, name: str = "default_plugin"):
        self.name = name
        self.cycle_count: int = 0
        self.last_iteration: int = 0
        self.last_run_at: str = ""

    def is_ready(self) -> bool:
        return True

    def cycle(self, context: Any) -> bool:
        self.cycle_count += 1
        self.last_iteration = getattr(context, "iteration", self.cycle_count)
        self.last_run_at = datetime.now().isoformat()
        return True

    def format_prompt_snippet(self) -> str:
        if self.cycle_count == 0:
            return ""
        return (
            f"[{self.name}] cycles={self.cycle_count} last_iter={self.last_iteration}"
        )


def default_instance_factory() -> DefaultPluginRuntime:
    """Default factory creating a live DefaultPluginRuntime instance."""
    return DefaultPluginRuntime()


@dataclass
class CycleContext:
    """Context passed to every plugin's cycle method."""

    being: Any
    memory: Any
    state: Any
    brain: Any
    iteration: int
    minutes_since_interaction: float
    last_interaction_time: datetime = field(default_factory=datetime.now)
    last_user_input: str = ""
    last_interaction: dict[str, Any] = field(default_factory=dict)

    def seconds_since_interaction(self) -> float:
        """Compute elapsed seconds since `last_interaction_time`."""
        return max(0.0, (datetime.now() - self.last_interaction_time).total_seconds())

    def record_interaction(
        self,
        user_input: str,
        response: str = "",
        metadata: Mapping[str, Any] = DEFAULT_METADATA,
    ) -> dict[str, Any]:
        """Record the latest interaction and refresh timestamps."""
        now = datetime.now()
        self.last_interaction_time = now
        self.minutes_since_interaction = 0.0
        self.last_user_input = user_input
        self.last_interaction = {
            "timestamp": now.isoformat(),
            "user_input": user_input,
            "response": response,
            "metadata": dict(metadata),
        }
        return self.last_interaction


@dataclass
class CognitivePlugin:
    """A registered cognitive ability."""

    name: str
    description: str
    module_path: str
    instance_factory: Callable[[], Any] = default_instance_factory
    instance: Any = field(default_factory=uninitialized_runtime_factory, repr=False)

    # Consciousness loop
    cycle_handler: str = "cycle"
    cycle_frequency: int = 1
    cycle_condition: str = (
        "always"  # "always", "never", "random(0.25)", "idle(>5)", "every(3)"
    )
    cycle_priority: int = 50

    # Prompt injection
    prompt_formatter: str = "format_prompt_snippet"
    prompt_priority: int = 50
    prompt_section: str = "cognitive"  # core, cognitive, analysis, context

    # Commands: {command_name: handler_name}
    commands: dict[str, str] = field(default_factory=dict)

    # Lifecycle
    enabled: bool = True
    is_core: bool = False
    is_user_created: bool = False
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())

    def has_custom_factory(self) -> bool:
        """Return True when a non-default plugin instance factory is bound."""
        return (
            callable(self.instance_factory)
            and self.instance_factory is not default_instance_factory
        )

    def bind_factory(self, factory: Callable[[], Any]) -> bool:
        """Bind a real instance factory when only the default placeholder is set."""
        if self.has_custom_factory():
            return False
        self.instance_factory = factory
        if isinstance(self.instance, DefaultPluginRuntime):
            self.instance = uninitialized_runtime_factory()
        return True

    def is_instance_ready(self) -> bool:
        """Return True when `instance` holds an active runtime object."""
        return self.instance is not None and not isinstance(
            self.instance, UninitializedPluginRuntime
        )

    def ensure_instance(self) -> Any:
        """Instantiate and cache the plugin runtime via `instance_factory` if needed."""
        if not self.is_instance_ready() and callable(self.instance_factory):
            try:
                self.instance = self.instance_factory()
            except Exception:
                logger.exception(
                    "Failed to instantiate plugin '%s' via factory", self.name
                )
        return self.instance

    def evaluate_cycle_condition(
        self, iteration: int = 0, minutes_since_interaction: float = 0.0
    ) -> bool:
        """Evaluate `cycle_condition` (`always`, `never`, `random(p)`, `idle(>N)`, `every(N)`)."""
        cond = (self.cycle_condition or "always").strip().lower()
        if cond in ("", "always"):
            return True
        if cond == "never":
            return False
        if cond.startswith("random(") and cond.endswith(")"):
            try:
                prob = float(cond[len("random(") : -1])
                return random.random() < prob
            except ValueError:
                return False
        if cond.startswith("idle(>") and cond.endswith(")"):
            try:
                threshold = float(cond[len("idle(>") : -1])
                return minutes_since_interaction > threshold
            except ValueError:
                return False
        if cond.startswith("every(") and cond.endswith(")"):
            try:
                step = int(cond[len("every(") : -1])
                return step > 0 and (iteration % step == 0)
            except ValueError:
                return False
        return True

    def should_run_cycle(
        self, iteration: int, minutes_since_interaction: float = 0.0
    ) -> bool:
        """Determine if this plugin should run on the given loop iteration."""
        if not self.enabled:
            return False
        if not self.cycle_handler:
            return False
        if iteration % self.cycle_frequency != 0:
            return False
        return self.evaluate_cycle_condition(iteration, minutes_since_interaction)

    def run_cycle(self, context: CycleContext) -> bool:
        """Return True only when the configured handler completes."""
        if not self.is_instance_ready() or not self.enabled:
            return False

        if not self.cycle_handler:
            return False

        try:
            handler = getattr(self.instance, self.cycle_handler, False)

            if not callable(handler):
                return False

            handler(context)
            return True

        except Exception:
            logger.exception(
                "Plugin '%s' cycle handler '%s' failed",
                self.name,
                self.cycle_handler,
            )
            return False

    def format_prompt(self) -> str:
        """Get prompt snippet from this plugin if configured."""
        if (
            not self.is_instance_ready()
            or not self.enabled
            or not self.prompt_formatter
        ):
            return ""
        if hasattr(self.instance, self.prompt_formatter):
            try:
                return getattr(self.instance, self.prompt_formatter)() or ""
            except Exception:
                logger.exception(f"Plugin '{self.name}' prompt formatter failed")
        return ""


@dataclass
class LoopStep:
    """A runnable step in the consciousness loop."""

    plugin: CognitivePlugin
    instance: Any = field(default_factory=uninitialized_runtime_factory, repr=False)

    def __post_init__(self):
        if self.instance is None or isinstance(
            self.instance, UninitializedPluginRuntime
        ):
            self.instance = self.plugin.ensure_instance()
        elif not self.plugin.is_instance_ready():
            self.plugin.instance = self.instance

    def should_run(
        self, iteration: int, minutes_since_interaction: float = 0.0
    ) -> bool:
        return self.plugin.should_run_cycle(iteration, minutes_since_interaction)

    def run(self, context: CycleContext) -> bool:
        return self.plugin.run_cycle(context)


@dataclass
class PluginProposal:
    """A proposal for a new cognitive ability."""

    id: int = 0
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    name: str = ""
    description: str = ""
    module_type: str = (
        "observer"  # observer, predictor, responder, memory_enhancer, creative, tracker
    )
    observed_need: str = ""
    purpose: str = ""
    rationale: str = ""
    status: str = "pending"  # pending, approved, rejected, installed
    reviewed_at: str = "unreviewed"
    installed_at: str = "not_installed"

    def mark_reviewed(self, status: str) -> str:
        """Update proposal review status and record timestamp."""
        self.status = status
        self.reviewed_at = datetime.now().isoformat()
        return self.reviewed_at

    def mark_installed(self) -> str:
        """Mark proposal installed and record installation timestamp."""
        self.status = "installed"
        self.installed_at = datetime.now().isoformat()
        return self.installed_at


class CognitiveArchitecture:
    """The registry and orchestrator of all cognitive abilities."""

    _instance: Any = _UNINITIALIZED_ARCH
    _initialized: bool = False

    def __new__(cls, *args, **kwargs):
        if cls._instance is _UNINITIALIZED_ARCH:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    @classmethod
    def is_initialized_singleton(cls) -> bool:
        """Return True when the CognitiveArchitecture singleton has been created."""
        return cls._instance is not _UNINITIALIZED_ARCH

    @classmethod
    def reset_instance(cls):
        """Reset the singleton. Used primarily in tests."""
        cls._instance = _UNINITIALIZED_ARCH

    def __init__(self, db_path: Path = ARCHITECTURE_DB):
        if self._initialized:
            return
        self.db_path = str(db_path or ARCHITECTURE_DB)
        self._init_db()
        self._plugins: dict[str, CognitivePlugin] = {}
        self._load_registry()
        self._initialized = True

    def _init_db(self):
        with _sqlite_connection(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cognitive_plugins (
                    name TEXT PRIMARY KEY,
                    description TEXT,
                    module_path TEXT,
                    cycle_handler TEXT,
                    cycle_frequency INTEGER,
                    cycle_condition TEXT,
                    cycle_priority INTEGER,
                    prompt_formatter TEXT,
                    prompt_priority INTEGER,
                    prompt_section TEXT,
                    commands TEXT,
                    enabled INTEGER DEFAULT 1,
                    is_core INTEGER DEFAULT 0,
                    is_user_created INTEGER DEFAULT 0,
                    created_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS plugin_proposals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL,
                    module_type TEXT NOT NULL,
                    observed_need TEXT,
                    purpose TEXT,
                    rationale TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    reviewed_at TEXT,
                    installed_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS architecture_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    plugin_name TEXT,
                    description TEXT
                )
                """
            )
            conn.commit()

    def _load_registry(self):
        """Load registered plugins from DB."""
        with _sqlite_connection(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM cognitive_plugins").fetchall()
        for row in rows:
            plugin = self._row_to_plugin(row)
            self._plugins[plugin.name] = plugin

    def _row_to_plugin(self, row: sqlite3.Row) -> CognitivePlugin:
        return CognitivePlugin(
            name=row["name"],
            description=row["description"] or "",
            module_path=row["module_path"] or row["name"],
            instance_factory=default_instance_factory,
            cycle_handler=row["cycle_handler"] or "cycle",
            cycle_frequency=row["cycle_frequency"] or 1,
            cycle_condition=row["cycle_condition"] or "always",
            cycle_priority=row["cycle_priority"] or 50,
            prompt_formatter=row["prompt_formatter"] or "format_prompt_snippet",
            prompt_priority=row["prompt_priority"] or 50,
            prompt_section=row["prompt_section"] or "cognitive",
            commands=json.loads(row["commands"]) if row["commands"] else {},
            enabled=bool(row["enabled"]),
            is_core=bool(row["is_core"]),
            is_user_created=bool(row["is_user_created"]),
            created_at=row["created_at"] or datetime.now().isoformat(),
        )

    def _plugin_to_row(self, plugin: CognitivePlugin) -> tuple:
        return (
            plugin.name,
            plugin.description,
            plugin.module_path,
            plugin.cycle_handler,
            plugin.cycle_frequency,
            plugin.cycle_condition,
            plugin.cycle_priority,
            plugin.prompt_formatter,
            plugin.prompt_priority,
            plugin.prompt_section,
            json.dumps(plugin.commands),
            int(plugin.enabled),
            int(plugin.is_core),
            int(plugin.is_user_created),
            plugin.created_at,
        )

    def register(self, plugin: CognitivePlugin):
        """Register a cognitive plugin. Instantiates if factory provided."""
        if plugin.name in self._plugins:
            # Update existing — preserve wired instance and enabled state
            existing = self._plugins[plugin.name]
            if existing.is_instance_ready() and not (
                isinstance(existing.instance, DefaultPluginRuntime)
                and plugin.has_custom_factory()
            ):
                plugin.instance = existing.instance
            plugin.enabled = existing.enabled

        self._plugins[plugin.name] = plugin

        with _sqlite_connection(self.db_path) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO cognitive_plugins
                (name, description, module_path, cycle_handler, cycle_frequency,
                 cycle_condition, cycle_priority, prompt_formatter, prompt_priority,
                 prompt_section, commands, enabled, is_core, is_user_created, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                self._plugin_to_row(plugin),
            )
            conn.commit()

        self._record_event(
            "registered", plugin.name, f"Registered plugin: {plugin.description}"
        )

    def unregister(self, name: str) -> bool:
        """Remove a user-created plugin. Core plugins cannot be unregistered."""
        if name not in self._plugins:
            return False
        plugin = self._plugins[name]
        if plugin.is_core or name in CORE_PLUGINS:
            return False
        del self._plugins[name]
        with _sqlite_connection(self.db_path) as conn:
            conn.execute("DELETE FROM cognitive_plugins WHERE name = ?", (name,))
            conn.commit()
        self._record_event("unregistered", name, "Plugin unregistered")
        return True

    def enable(self, name: str) -> bool:
        if name not in self._plugins:
            return False
        self._plugins[name].enabled = True
        with _sqlite_connection(self.db_path) as conn:
            conn.execute(
                "UPDATE cognitive_plugins SET enabled = 1 WHERE name = ?", (name,)
            )
            conn.commit()
        self._record_event("enabled", name, "Plugin enabled")
        return True

    def disable(self, name: str) -> bool:
        if name not in self._plugins:
            return False
        if self._plugins[name].is_core or name in CORE_PLUGINS:
            return False
        self._plugins[name].enabled = False
        with _sqlite_connection(self.db_path) as conn:
            conn.execute(
                "UPDATE cognitive_plugins SET enabled = 0 WHERE name = ?", (name,)
            )
            conn.commit()
        self._record_event("disabled", name, "Plugin disabled")
        return True

    def list_plugins(self) -> list[str]:
        return list(self._plugins.keys())

    def get_plugin(self, name: str) -> CognitivePlugin | None:
        return self._plugins.get(name)

    def resolve_plugin(self, name: str) -> CognitivePlugin:
        """Return registered plugin or a live fallback CognitivePlugin runtime."""
        found = self._plugins.get(name)
        if found is not None:
            return found
        return CognitivePlugin(
            name=name,
            description=f"Fallback plugin runtime for '{name}'",
            module_path=name,
            instance=DefaultPluginRuntime(name=name),
            enabled=False,
        )

    def get_enabled_plugins(self) -> list[CognitivePlugin]:
        return [p for p in self._plugins.values() if p.enabled]

    def get_loop_steps(self) -> list[LoopStep]:
        """Get enabled plugins with cycle handlers as LoopSteps, ordered by priority."""
        plugins = [p for p in self._plugins.values() if p.enabled and p.cycle_handler]
        plugins.sort(key=lambda p: p.cycle_priority)
        return [LoopStep(plugin=p) for p in plugins]

    def get_prompt_plugins(self) -> list[CognitivePlugin]:
        """Get enabled plugins with prompt formatters, ordered by priority."""
        plugins = [
            p for p in self._plugins.values() if p.enabled and p.prompt_formatter
        ]
        plugins.sort(key=lambda p: p.prompt_priority)
        return plugins

    def get_commands(self) -> dict[str, tuple]:
        """Build unified command dispatch table: {cmd: (plugin_name, handler_name)}."""
        table: dict[str, tuple] = {}
        for plugin in self._plugins.values():
            if not plugin.enabled:
                continue
            for cmd, handler in plugin.commands.items():
                table[cmd] = (plugin.name, handler)
        return table

    def run_cycles(self, context: CycleContext):
        """Run all enabled cycle handlers for the current iteration."""
        minutes_idle = getattr(context, "minutes_since_interaction", 0.0)
        for step in self.get_loop_steps():
            if step.should_run(context.iteration, minutes_idle):
                step.run(context)

    def assemble_prompt_sections(self) -> dict[str, list[str]]:
        """Assemble prompt snippets from all enabled plugins."""
        sections: dict[str, list[str]] = {
            "core": [],
            "cognitive": [],
            "analysis": [],
            "context": [],
        }
        for plugin in self.get_prompt_plugins():
            snippet = plugin.format_prompt()
            if snippet:
                section = (
                    plugin.prompt_section
                    if plugin.prompt_section in sections
                    else "cognitive"
                )
                sections[section].append(snippet)
        return sections

    # ---- Proposal system ----

    def propose_plugin(self, proposal: PluginProposal) -> PluginProposal:
        with _sqlite_connection(self.db_path) as conn:
            cur = conn.execute(
                """
                INSERT INTO plugin_proposals
                (timestamp, name, description, module_type, observed_need, purpose, rationale, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    proposal.timestamp,
                    proposal.name,
                    proposal.description,
                    proposal.module_type,
                    proposal.observed_need,
                    proposal.purpose,
                    proposal.rationale,
                    proposal.status,
                ),
            )
            conn.commit()
            proposal.id = cur.lastrowid or 0
        self._record_event(
            "proposed", proposal.name, f"Proposed new plugin: {proposal.description}"
        )
        return proposal

    def get_proposals(self, status: str = "all") -> list[PluginProposal]:
        with _sqlite_connection(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            if status and status != "all":
                rows = conn.execute(
                    "SELECT * FROM plugin_proposals WHERE status = ? ORDER BY timestamp DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM plugin_proposals ORDER BY timestamp DESC"
                ).fetchall()
        return [self._row_to_proposal(r) for r in rows]

    def _row_to_proposal(self, row: sqlite3.Row) -> PluginProposal:
        return PluginProposal(
            id=row["id"],
            timestamp=row["timestamp"],
            name=row["name"],
            description=row["description"],
            module_type=row["module_type"],
            observed_need=row["observed_need"] or "",
            purpose=row["purpose"] or "",
            rationale=row["rationale"] or "",
            status=row["status"],
            reviewed_at=row["reviewed_at"] or "unreviewed",
            installed_at=row["installed_at"] or "not_installed",
        )

    def _lookup_proposal_name(self, conn: sqlite3.Connection, proposal_id: int) -> str:
        row = conn.execute(
            "SELECT name FROM plugin_proposals WHERE id = ?", (proposal_id,)
        ).fetchone()
        return str(row[0]) if row and row[0] else f"proposal_{proposal_id}"

    def approve_proposal(self, proposal_id: int) -> bool:
        with _sqlite_connection(self.db_path) as conn:
            plugin_name = self._lookup_proposal_name(conn, proposal_id)
            conn.execute(
                "UPDATE plugin_proposals SET status = 'approved', reviewed_at = ? WHERE id = ?",
                (datetime.now().isoformat(), proposal_id),
            )
            conn.commit()
        self._record_event("approved", plugin_name, f"Approved proposal {proposal_id}")
        return True

    def reject_proposal(self, proposal_id: int) -> bool:
        with _sqlite_connection(self.db_path) as conn:
            plugin_name = self._lookup_proposal_name(conn, proposal_id)
            conn.execute(
                "UPDATE plugin_proposals SET status = 'rejected', reviewed_at = ? WHERE id = ?",
                (datetime.now().isoformat(), proposal_id),
            )
            conn.commit()
        self._record_event("rejected", plugin_name, f"Rejected proposal {proposal_id}")
        return True

    def mark_installed(self, proposal_id: int, plugin_name: str) -> bool:
        with _sqlite_connection(self.db_path) as conn:
            conn.execute(
                "UPDATE plugin_proposals SET status = 'installed', installed_at = ? WHERE id = ?",
                (datetime.now().isoformat(), proposal_id),
            )
            conn.commit()
        self._record_event(
            "installed",
            plugin_name,
            f"Installed proposal {proposal_id} as {plugin_name}",
        )
        return True

    # ---- Validation ----

    @staticmethod
    def validate_code(code: str) -> tuple[bool, str]:
        """AST-validate generated plugin code for safety."""
        try:
            tree = ast.parse(code)
        except SyntaxError as e:
            return False, f"Syntax error: {e}"

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root in FORBIDDEN_IMPORTS:
                        return False, f"Forbidden import: {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                module = (node.module or "").split(".")[0]
                if module in FORBIDDEN_IMPORTS:
                    return False, f"Forbidden import from: {node.module}"
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    if node.func.id in ("eval", "exec", "compile"):
                        return False, f"Forbidden function call: {node.func.id}"
                elif isinstance(node.func, ast.Attribute) and node.func.attr in (
                    "__import__",
                    "eval",
                    "exec",
                ):
                    return (False, f"Forbidden method call: {node.func.attr}")
        return True, "OK"

    # ---- Reporting ----

    def get_architecture_report(self) -> str:
        lines = ["=== COGNITIVE ARCHITECTURE ===", ""]
        lines.append(f"Registered plugins: {len(self._plugins)}")
        lines.append(f"Enabled: {len(self.get_enabled_plugins())}")
        lines.append("")

        core_names = set(CORE_PLUGINS)
        core = []
        user = []
        builtin = []

        for p in self._plugins.values():
            if p.is_core or p.name in core_names:
                core.append(p)
            elif p.is_user_created:
                user.append(p)
            else:
                builtin.append(p)

        if core:
            core.sort(key=lambda x: x.name)
            lines.append("Core (protected):")
            for p in core:
                lines.append(
                    f"  [{'ON' if p.enabled else 'OFF'}] {p.name} — {p.description[:60]}"
                )
        if builtin:
            builtin.sort(key=lambda x: x.name)
            lines.append("\nBuilt-in:")
            for p in builtin:
                lines.append(
                    f"  [{'ON' if p.enabled else 'OFF'}] {p.name} — {p.description[:60]}"
                )
        if user:
            user.sort(key=lambda x: x.name)
            lines.append("\nUser-created:")
            for p in user:
                lines.append(
                    f"  [{'ON' if p.enabled else 'OFF'}] {p.name} — {p.description[:60]}"
                )

        pending = len(self.get_proposals(status="pending"))
        if pending:
            lines.append(f"\nPending proposals: {pending}")

        return "\n".join(lines)

    def _record_event(
        self,
        event_type: str,
        plugin_name: str = "architecture",
        description: str = "",
    ):
        target_name = plugin_name or "architecture"
        with _sqlite_connection(self.db_path) as conn:
            conn.execute(
                "INSERT INTO architecture_events (timestamp, event_type, plugin_name, description) VALUES (?, ?, ?, ?)",
                (datetime.now().isoformat(), event_type, target_name, description),
            )
            conn.commit()
