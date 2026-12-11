"""Record Ruff diagnostics with function attribution without editing source files."""

from __future__ import annotations

import argparse
import ast
import json
import subprocess
import tokenize
from collections import Counter
from pathlib import Path

RUFF_VERSION = "0.17.6"
QUALITY_ARGS = (
    "check",
    ".",
    "--exclude",
    "venv",
    "--exclude",
    ".venv",
    "--exclude",
    "chroma_db",
    "--ignore",
    "E701,E402",
    "--output-format",
    "json",
)


class ScopeIndex(ast.NodeVisitor):
    """Index lexical class and function ranges, including decorated definitions."""

    def __init__(self) -> None:
        self.parents: list[str] = []
        self.ranges: list[tuple[int, int, int, str]] = []

    def _visit_scope(
        self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        self.parents.append(node.name)
        if not isinstance(node, ast.ClassDef):
            first_line = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            if node.end_lineno is not None:
                self.ranges.append(
                    (
                        len(self.parents),
                        first_line,
                        node.end_lineno,
                        ".".join(self.parents),
                    )
                )
        self.generic_visit(node)
        self.parents.pop()

    visit_ClassDef = _visit_scope
    visit_FunctionDef = _visit_scope
    visit_AsyncFunctionDef = _visit_scope

    def at(self, row: int) -> str:
        containing = (entry for entry in self.ranges if entry[1] <= row <= entry[2])
        return max(containing, default=(0, 0, 0, "<module>"))[3]


def run(root: Path, command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command, cwd=root, capture_output=True, text=True, check=False
    )


def require_success(result: subprocess.CompletedProcess[str]) -> str:
    if result.returncode:
        raise ValueError(
            f"{result.args[0]} exited {result.returncode}: {result.stderr.strip()}"
        )
    return result.stdout.strip()


def inventory(root: Path, ruff: str) -> dict:
    root = root.resolve()
    checkout = Path(
        require_success(run(root, ["git", "rev-parse", "--show-toplevel"]))
    ).resolve()
    if root != checkout:
        raise ValueError("Pass the Git checkout root, not a subdirectory.")
    commit = require_success(run(root, ["git", "rev-parse", "HEAD"]))
    dirty = bool(require_success(run(root, ["git", "status", "--porcelain"])))
    version = require_success(run(root, [ruff, "--version"]))
    if version != f"ruff {RUFF_VERSION}":
        raise ValueError(f"Expected ruff {RUFF_VERSION}, got {version}.")
    result = run(root, [ruff, *QUALITY_ARGS])
    if result.returncode not in (0, 1):
        require_success(result)
    raw = json.loads(result.stdout)
    if not isinstance(raw, list) or bool(raw) != (result.returncode == 1):
        raise ValueError("Ruff exit code and diagnostics do not agree.")
    indexes: dict[Path, ScopeIndex | None] = {}
    attribution_errors: dict[str, str] = {}
    records = []
    for item in raw:
        path = (root / item["filename"]).resolve()
        if not path.is_relative_to(root):
            raise ValueError("Ruff reported a diagnostic outside the checkout.")
        relative = path.relative_to(root).as_posix()
        if path not in indexes:
            index = ScopeIndex()
            try:
                with tokenize.open(path) as source:
                    index.visit(ast.parse(source.read(), filename=relative))
            except (LookupError, OSError, SyntaxError, UnicodeError) as exc:
                indexes[path] = None
                attribution_errors[relative] = type(exc).__name__
            else:
                indexes[path] = index
        row = item["location"]["row"]
        col = item["location"]["column"]
        index = indexes[path]
        records.append(
            {
                "path": relative,
                "line": row,
                "column": col,
                "code": item["code"],
                "message": item["message"],
                "function": index.at(row) if index is not None else None,
            }
        )
    records.sort(key=lambda r: (r["path"], r["line"], r["column"], r["code"] or ""))
    return {
        "schema": 1,
        "commit": commit,
        "dirty": dirty,
        "ruff_version": version,
        "ruff_args": list(QUALITY_ARGS),
        "ruff_exit": result.returncode,
        "diagnostic_count": len(records),
        "counts": dict(Counter(r["code"] or "<unclassified>" for r in records)),
        "attribution_errors": attribution_errors,
        "diagnostics": records,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument(
        "--ruff", default="ruff", help="Ruff binary (or absolute executable path)"
    )
    args = parser.parse_args()
    try:
        report = inventory(args.root, args.ruff)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        parser.exit(2, f"lint-doctor: {exc}\n")
    print(json.dumps(report, indent=2, sort_keys=True))
    return report["ruff_exit"]


if __name__ == "__main__":
    raise SystemExit(main())
