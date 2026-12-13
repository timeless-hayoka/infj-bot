import pytest

from tools.selfcheck import SelfCheckRunner


@pytest.mark.parametrize(
    "healthy,message,expected",
    [
        (True, "Healthy", 0),
        (True, "WARNING: optional feature absent", 1),
        (False, "Cannot import config", 2),
        (False, "Missing core plugins", 2),
        (False, "Database integrity failed", 2),
        (False, "CRITICAL: subsystem failed", 2),
    ],
)
def test_health_severity(healthy, message, expected):
    runner = SelfCheckRunner()

    def check():
        return runner._make_check(
            "synthetic", healthy, message, 0
        )

    runner._checks = {"synthetic": check}
    _, severity = runner.run()

    assert severity == expected
