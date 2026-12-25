# ruff: noqa: N999 - legacy public filename or repository compatibility shim
"""Compatibility shim that maps ``drift.core`` to the real top-level ``core`` package.

This lets the historical import style keep working while the actual package
layout remains rooted at ``core/``.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_CORE_DIR = _REPO_ROOT / "core"
__path__ = [str(_CORE_DIR)]

_model_types = importlib.import_module("core.model_types")
sys.modules.setdefault("drift.core.types", _model_types)
