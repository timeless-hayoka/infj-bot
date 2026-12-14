import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from drift.core.brain import DriftBrain


@pytest.fixture
def brain(monkeypatch):
    from drift.core import being
    from drift.core import brain as module

    monkeypatch.setattr(module, "DRIFT_USE_HF", False)
    monkeypatch.setattr(
        being,
        "get_being",
        lambda: SimpleNamespace(state=SimpleNamespace(energy=0.7)),
    )

    b = object.__new__(DriftBrain)
    b.sdk = "local"
    b.history = []
    b._max_history = 8
    b.primary_model_name = "local-test"
    b.critic_model_name = "critic-test"
    b.scope = None
    b.logger = Mock()
    b.chain_navigator = Mock()
    b.chain_navigator.get_prompt_block.return_value = ""
    b._enhanced_security_check = Mock(
        return_value=SimpleNamespace(
            blocked=False,
            warn=False,
        )
    )
    b.get_system_instruction = Mock(return_value="Test")
    b._current_request_budget = Mock(return_value=None)
    b._check_grounded_response = lambda text: text
    b._generate = Mock(return_value="Acknowledged")
    return b


def test_local_turn_is_recorded(brain):
    brain.think("My identifier is KEVIN-4827")

    assert brain.history == [
        "User: My identifier is KEVIN-4827",
        "Bot: Acknowledged",
    ]


def test_history_records_reviewed_response_instead_of_draft(brain):
    brain._generate.side_effect = ["Unverified draft", "Reviewed answer"]

    assert brain.think("Check this") == "Reviewed answer"
    assert brain.history[-1] == "Bot: Reviewed answer"


def test_previous_turn_reaches_next_prompt(brain):
    brain.think("My identifier is KEVIN-4827")
    brain._generate.reset_mock()

    brain.think("What is my identifier?")

    primary_prompt = brain._generate.call_args_list[0].args[2]
    assert "KEVIN-4827" in primary_prompt


def test_critic_receives_previous_context(brain):
    brain.history = [
        "User: My identifier is KEVIN-4827",
        "Bot: Acknowledged",
    ]

    brain.think("What is my identifier?")

    critic_prompt = brain._generate.call_args_list[1].args[2]
    payload = json.loads(critic_prompt)

    assert "KEVIN-4827" in payload["request_and_context"]


def test_history_limit_is_respected(brain):
    for i in range(6):
        brain.think(f"Test message {i}")

    assert len(brain.history) == 8
    assert brain.history[-2] == "User: Test message 5"
