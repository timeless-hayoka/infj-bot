from __future__ import annotations

import importlib.util
from pathlib import Path


def _load_validator_module():
    path = Path(__file__).resolve().parents[1] / "10_step_validator.py"
    spec = importlib.util.spec_from_file_location("ten_step_validator", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_10_step_validator_benchmarks_scores_100_percent() -> None:
    mod = _load_validator_module()
    repo_root = Path(__file__).resolve().parents[1]
    validator = mod.DeepValidator(str(repo_root / "benchmarks"), mode="fast")
    report = validator.execute()

    py_report = report["python"]
    assert py_report["total_files"] >= 2
    assert py_report["passed_all"] == py_report["total_files"]
    assert py_report["failures"] == []
    assert all(sig["validation_score"] == 100 for sig in py_report["signatures"])


def test_10_step_validator_handles_relative_path_and_skips_dot_venv(
    tmp_path: Path, monkeypatch
) -> None:
    mod = _load_validator_module()
    pkg = tmp_path / "sample_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text('"""Sample package."""\n', encoding="utf-8")
    (pkg / "helper.py").write_text(
        'def add(a: int, b: int) -> int:\n    """Add two integers.\n\n    >>> add(2, 3)\n    5\n    """\n    return a + b\n',
        encoding="utf-8",
    )
    dot_venv = pkg / ".venv"
    dot_venv.mkdir()
    (dot_venv / "broken.py").write_text("def syntax error(\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    validator = mod.DeepValidator("sample_pkg", mode="fast")
    report = validator.execute()

    py_report = report["python"]
    assert py_report["total_files"] == 2
    assert py_report["passed_all"] == 2
    assert py_report["failures"] == []
    assert all(sig["validation_score"] == 100 for sig in py_report["signatures"])


def test_10_step_validator_catches_syntax_error(tmp_path: Path) -> None:
    mod = _load_validator_module()
    bad = tmp_path / "bad_mod.py"
    bad.write_text("def oops(:\n    pass\n", encoding="utf-8")

    validator = mod.DeepValidator(str(tmp_path), mode="fast")
    report = validator.execute()

    py_report = report["python"]
    assert py_report["total_files"] == 1
    assert py_report["passed_all"] == 0
    assert len(py_report["failures"]) == 1
    assert py_report["failures"][0]["checks"]["1_syntax"]["passed"] is False


def test_10_step_validator_does_not_exclude_ancestor_lib_dir(tmp_path: Path) -> None:
    mod = _load_validator_module()
    target = tmp_path / "lib" / "project"
    target.mkdir(parents=True)
    (target / "ok.py").write_text('"""Ok module."""\n\nVALUE = 1\n', encoding="utf-8")

    validator = mod.DeepValidator(str(target), mode="fast")
    report = validator.execute()
    assert report["python"]["total_files"] == 1
    assert report["python"]["passed_all"] == 1
