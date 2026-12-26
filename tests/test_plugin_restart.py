import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "module,name",
    [
        ("drift.core.emotional_field", "emotional_field"),
        ("drift.core.plugins.values", "values"),
    ],
)
def test_plugin_factory_survives_restart(tmp_path, module, name):
    env = os.environ.copy()
    env["DRIFT_OS_ROOT"] = str(tmp_path)

    probe = f"""
import importlib
from drift.core.cognitive_architecture import CognitiveArchitecture

importlib.import_module({module!r})

arch = CognitiveArchitecture()
plugin = arch.get_plugin({name!r})

assert plugin is not None, "Registration missing"
assert callable(plugin.instance_factory), "Factory missing"
assert plugin.has_custom_factory(), f"Expected custom factory, got {{plugin.instance_factory!r}}"
"""

    for phase in ("initial registration", "restart"):
        result = subprocess.run(
            [sys.executable, "-c", probe],
            check=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

        assert result.returncode == 0, f"{phase}: {result.stdout}\n{result.stderr}"
