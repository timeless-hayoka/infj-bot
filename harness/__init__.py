# ruff: noqa: N999
"""Recursive Cognitive Matrix & Seed-and-Kill Restart Test Harness for INFJ-Bot (PHI//DRIFT).

Strictly operates on isolated test directories and synthetic fixtures.
Never touches production memory stores.
"""

from __future__ import annotations

VALID_STATUSES = ("verified", "failed", "blocked", "not_run")
MATRIX_ROWS = (
    "Memory",
    "Attention",
    "Reasoning",
    "Self-Monitoring",
    "Failure / Graceful Degradation",
)
