"""Check that the maintenance PR adds no Ruff findings to its target branch."""

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path


def findings(root: Path) -> Counter:
    result = subprocess.run(
        [
            "ruff",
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
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr or "Ruff could not complete its scan")

    lines_by_file = {}
    counts = Counter()
    for diagnostic in json.loads(result.stdout):
        path = Path(diagnostic["filename"])
        if path not in lines_by_file:
            lines_by_file[path] = path.read_text(encoding="utf-8").splitlines()
        lines = lines_by_file[path]
        index = diagnostic["location"]["row"] - 1
        line = lines[index].strip() if 0 <= index < len(lines) else ""
        counts[
            (
                str(path.relative_to(root)),
                diagnostic["code"],
                diagnostic["message"],
                line,
            )
        ] += 1
    return counts


def main() -> int:
    base, candidate = (Path(arg).resolve() for arg in sys.argv[1:])
    baseline = findings(base)
    current = findings(candidate)
    added = current - baseline
    print(
        f"Ruff findings: {baseline.total()} in the base, {current.total()} in the PR."
    )
    print(f"Removed: {(baseline - current).total()}. New: {added.total()}.")
    for (file, code, message, line), count in sorted(added.items()):
        print(f"{file}: {code} {message} ({count} occurrence(s)): {line}")
    return int(bool(added))


if __name__ == "__main__":
    raise SystemExit(main())
