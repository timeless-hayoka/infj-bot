"""Grounded results belong to the active request context."""

from contextvars import Context

from drift.core.safe_math_integration import (
    GroundedResult,
    active_grounded_math_var,
)


def test_grounded_math_does_not_leak_between_independent_contexts():
    first, second = Context(), Context()
    result = GroundedResult("1+1", {"ok": True, "result": 2})
    token = first.run(active_grounded_math_var.set, [result])
    try:
        assert first.run(active_grounded_math_var.get) == [result]
        assert second.run(active_grounded_math_var.get) is None
    finally:
        first.run(active_grounded_math_var.reset, token)
    assert first.run(active_grounded_math_var.get) is None
