
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from drift.core.cognitive_architecture import CognitivePlugin
from drift.core.cognitive_orchestrator import CognitiveOrchestrator
from drift.core import resilience


class Probe:
    def __init__(self, fails):
        self.fails = fails

    def cycle(self, context):
        if self.fails:
            raise RuntimeError("Synthetic cycle failure")

    def prompt(self):
        return "Synthetic workspace contribution for testing."


@pytest.mark.parametrize("fails", [False, True])
def test_orchestrator_reports_actual_execution(monkeypatch, fails):
    plugin = CognitivePlugin(
        name="probe",
        description="Synthetic execution probe",
        module_path="synthetic",
        instance=Probe(fails),
        cycle_handler="cycle",
        prompt_formatter="prompt",
    )

    breaker = Mock()
    breaker.can_execute.return_value = True

    manager = Mock()
    manager.get_breaker.return_value = breaker

    monkeypatch.setattr(
        resilience,
        "get_resilience",
        lambda: manager,
    )

    orch = object.__new__(CognitiveOrchestrator)
    orch.PHASES = {"test": ["probe"]}
    orch.arch = Mock()
    orch.arch.get_plugin.return_value = plugin
    orch.workspace = Mock()
    orch.bus = Mock()
    orch.bus.get_recent.return_value = []
    orch.turn_logs = []
    orch._broadcast_workspace_winner = Mock()

    context = SimpleNamespace(iteration=1)
    log = orch.run_cycle(context)

    if fails:
        assert log.phases["test"] == []
        breaker.record_success.assert_not_called()
        breaker.record_failure.assert_called_once()
        orch.bus.publish.assert_not_called()
        orch.workspace.submit.assert_not_called()
    else:
        assert log.phases["test"] == ["probe"]
        breaker.record_success.assert_called_once()
        breaker.record_failure.assert_not_called()
        orch.bus.publish.assert_called_once()
        orch.workspace.submit.assert_called_once()
