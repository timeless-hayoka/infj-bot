"""Run the offline DRIFT regression suite and record its evidence."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    output = (args.output_dir or ROOT / "logs" / f"validation-{stamp}").resolve()
    output.mkdir(parents=True, exist_ok=True)
    python = sys.executable
    results = []

    with tempfile.TemporaryDirectory(prefix="drift-validation-") as scratch:
        state = Path(scratch) / "state"
        home = Path(scratch) / "home"
        state.mkdir()
        home.mkdir()
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(home),
            "DRIFT_OS_ROOT": str(state),
            "INFJ_DATA_DIR": str(state),
            "DRIFT_USE_LOCAL_EMBEDDINGS": "1",
            "DRIFT_VALIDATION_OFFLINE": "1",
            "STRONG_CONTINUOUS_MODE": "false",
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "ANONYMIZED_TELEMETRY": "False",
            "API_KEY": "ci-placeholder-not-for-production",
            "GEMINI_API_KEY": "ci-placeholder-not-for-production",
        }
        commands = {
            "provenance": ["git", "rev-parse", "HEAD"],
            "syntax": [
                python,
                "-m",
                "compileall",
                "-q",
                "core",
                "interfaces",
                "memory",
                "automation",
                "tests",
            ],
            "dependencies": [python, "-m", "pip", "check"],
            "pytest": [
                python,
                "-m",
                "pytest",
                "tests/",
                "-q",
                "-ra",
                "--tb=short",
                f"--junitxml={output / 'pytest.xml'}",
            ],
            "preference-stress": [
                python,
                "tests/preference_stress_runner.py",
                "--selftest",
            ],
        }
        for name, command in commands.items():
            logfile = output / f"{name}.log"
            try:
                with logfile.open("w", encoding="utf-8") as log:
                    returncode = subprocess.run(
                        command,
                        cwd=ROOT,
                        env=env,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        timeout=1200,
                        check=False,
                    ).returncode
            except (OSError, subprocess.TimeoutExpired) as exc:
                with logfile.open("a", encoding="utf-8") as log:
                    print(exc, file=log)
                returncode = 1
            status = "PASS" if returncode == 0 else "FAIL"
            results.append(
                {
                    "name": name,
                    "status": status,
                    "returncode": returncode,
                    "log": logfile.name,
                }
            )
            print(f"{name}: {status}", flush=True)
            if returncode != 0:
                print(logfile.read_text(encoding="utf-8", errors="replace"), flush=True)

    summary = {"timestamp": stamp, "python": sys.version, "results": results}
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(f"Evidence: {output}", flush=True)
    return int(any(result["returncode"] != 0 for result in results))


if __name__ == "__main__":
    raise SystemExit(main())
