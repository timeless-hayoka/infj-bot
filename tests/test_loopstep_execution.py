
import pytest

from drift.core.cognitive_architecture import (
    CognitivePlugin,
    LoopStep,
)


class Probe:
    def __init__(self, fails):
        self.fails = fails

    def cycle(self, context):
        if self.fails:
            raise RuntimeError("Synthetic failure")


@pytest.mark.parametrize("fails", [False, True])
def test_loopstep_propagates_result(fails):
    plugin = CognitivePlugin(
        name="loopstep_probe",
        description="Execution propagation test",
        module_path="synthetic",
        instance=Probe(fails),
        cycle_handler="cycle",
    )

    step = LoopStep(plugin=plugin)

    assert step.run(None) is (not fails)
