
import pytest

from drift.core.cognitive_architecture import CognitivePlugin


class HealthyPlugin:
    def cycle(self, context):
        pass


class BrokenPlugin:
    def cycle(self, context):
        raise RuntimeError("Synthetic failure")


class InvalidPlugin:
    cycle = 42


@pytest.mark.parametrize(
    "instance,handler,enabled,expected",
    [
        (HealthyPlugin(), "cycle", True, True),
        (None, "cycle", True, False),
        (HealthyPlugin(), "absent", True, False),
        (BrokenPlugin(), "cycle", True, False),
        (HealthyPlugin(), "cycle", False, False),
        (InvalidPlugin(), "cycle", True, False),
    ],
    ids=[
        "healthy",
        "missing_instance",
        "missing_handler",
        "handler_exception",
        "disabled",
        "non_callable",
    ],
)
def test_plugin_execution_result(
    instance, handler, enabled, expected
):
    plugin = CognitivePlugin(
        name="execution_probe",
        description="Synthetic regression test",
        module_path="synthetic",
        instance=instance,
        cycle_handler=handler,
        enabled=enabled,
    )

    assert plugin.run_cycle(None) is expected
