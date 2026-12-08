"""Regression checks for the read-only Ruff inventory."""

import ast
import json
import subprocess

import pytest

from scripts import lint_doctor


def test_attributes_nested_functions_and_decorators():
    index = lint_doctor.ScopeIndex()
    index.visit(
        ast.parse(
            "class C:\n    @marker\n    async def outer(self):\n        def inner():\n            pass\n        return inner\n"
        )
    )
    assert index.at(1) == "<module>"
    assert index.at(2) == "C.outer"
    assert index.at(5) == "C.outer.inner"
    assert index.at(6) == "C.outer"


def fake_run(root, diagnostics, *, version=lint_doctor.RUFF_VERSION, code=1):
    responses = iter(
        [
            (0, str(root), ""),
            (0, "test-sha", ""),
            (0, "", ""),
            (0, f"ruff {version}", ""),
            (code, json.dumps(diagnostics), ""),
        ]
    )
    return lambda _root, args: subprocess.CompletedProcess(args, *next(responses))


def diagnostic(path):
    return {
        "filename": str(path),
        "location": {"row": 2, "column": 5},
        "code": "S110",
        "message": "example",
    }


def test_reports_revision_and_relative_attribution(tmp_path, monkeypatch):
    path = tmp_path / "adapter.py"
    source = "def process():\n    pass\n"
    path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(lint_doctor, "run", fake_run(tmp_path, [diagnostic(path)]))
    report = lint_doctor.inventory(tmp_path, "ruff")
    assert report["commit"] == "test-sha"
    assert report["counts"] == {"S110": 1}
    assert report["diagnostics"][0]["path"] == "adapter.py"
    assert report["diagnostics"][0]["function"] == "process"
    assert path.read_text(encoding="utf-8") == source


def test_rejects_paths_outside_checkout(tmp_path, monkeypatch):
    monkeypatch.setattr(
        lint_doctor,
        "run",
        fake_run(tmp_path, [diagnostic(tmp_path.parent / "escape.py")]),
    )
    with pytest.raises(ValueError, match="outside the checkout"):
        lint_doctor.inventory(tmp_path, "ruff")


def test_rejects_unpinned_ruff(tmp_path, monkeypatch):
    monkeypatch.setattr(lint_doctor, "run", fake_run(tmp_path, [], version="0.0.1"))
    with pytest.raises(ValueError, match="Expected ruff"):
        lint_doctor.inventory(tmp_path, "ruff")


def test_rejects_inconsistent_lint_result(tmp_path, monkeypatch):
    monkeypatch.setattr(lint_doctor, "run", fake_run(tmp_path, []))
    with pytest.raises(ValueError, match="do not agree"):
        lint_doctor.inventory(tmp_path, "ruff")
