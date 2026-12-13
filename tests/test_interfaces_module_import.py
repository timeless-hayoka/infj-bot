"""Regression: CLI export must not shadow drift.interfaces.main."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_fresh_import_main_is_submodule_not_cli_function(tmp_path):
    (tmp_path / "main.py").write_text('marker = "submodule"\n', encoding="utf-8")
    (tmp_path / "cli.py").write_text(
        'def main():\n    return "cli"\n\ndef build_parser():\n    return "parser"\n',
        encoding="utf-8",
    )
    code = """
import sys
from types import ModuleType
import drift.interfaces as package
package.__path__ = [sys.argv[1]]
from drift.interfaces import main, build_parser
from drift.interfaces.cli import main as cli_main
assert isinstance(main, ModuleType), repr(main)
assert main.marker == "submodule"
assert build_parser() == "parser"
assert cli_main() == "cli"
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONNOUSERSITE": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
