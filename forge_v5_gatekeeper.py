#!/usr/bin/env python3
"""Backward-compatible shim — canonical gatekeeper lives in AI-Forge-Protocol."""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path

from core.forge_gate import _afp_src, _ensure_import_path

_ensure_import_path()


def _load_canonical_module():
    src = _afp_src()
    if src is None:
        return None
    canonical = src / "forge_v5_gatekeeper.py"
    if not canonical.is_file() or canonical.resolve() == Path(__file__).resolve():
        return None
    spec = importlib.util.spec_from_file_location("_afp_forge_v5_gatekeeper", canonical)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_canonical = _load_canonical_module()

if _canonical is not None:
    ForgeValidator = _canonical.ForgeValidator
    generate_scope_hash = _canonical.generate_scope_hash
    verify_scope_lock = _canonical.verify_scope_lock
else:

    class ForgeValidator:  # type: ignore[no-redef]
        """No-op fallback when AI-Forge-Protocol is not installed locally."""

        def __init__(self, target_dir: str = "."):
            self.target_dir = target_dir

        def validate_code_blocks(self, _text: str) -> dict:
            return {"passed": 0, "failed": 0, "languages": {}, "skipped": True}

        def run_validation(self) -> dict:
            return {"passed": 0, "failed": 0, "languages": {}, "skipped": True}

    def generate_scope_hash(data: str) -> str:  # type: ignore[no-redef]
        return hashlib.sha256(data.encode("utf-8")).hexdigest()

    def verify_scope_lock(data: str, expected_hash: str) -> bool:  # type: ignore[no-redef]
        return generate_scope_hash(data) == expected_hash


if __name__ == "__main__":
    import json

    if len(sys.argv) < 2:
        print("Usage: forge_v5_gatekeeper.py <target_directory>")
        sys.exit(1)

    target = sys.argv[1]
    print(f"🔥 INITIALIZING FORGE V5 GATEKEEPER ON: {target}")

    validator = ForgeValidator(target)
    report = validator.run_validation()

    print("\n📊 PARTIAL PASS INTELLIGENCE REPORT:")
    print(json.dumps(report, indent=2))

    if report["failed"] > 0:
        sys.exit(1)
    sys.exit(0)
