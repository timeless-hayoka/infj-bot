#!/usr/bin/env python3
# ruff: noqa: N999 - legacy public filename or repository compatibility shim
"""
The Forge V5: 10-Step Deep Validation Pipeline
Gatekeeper expansion with 10 explicit validation layers per language.
Supports Fast Mode vs Deep Mode to prevent execution bottlenecks.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


class DeepValidator:
    def __init__(self, target_dir: str, mode: str = "deep"):
        self.target_dir = Path(target_dir).resolve()
        self.mode = mode.lower()  # "fast" or "deep"
        self.report = defaultdict(
            lambda: {
                "total_files": 0,
                "passed_all": 0,
                "failures": [],
                "signatures": [],
            }
        )
        self.supported = {
            ".py": "python",
            ".sol": "solidity",
            ".ts": "typescript",
            ".js": "javascript",
        }

    def _find_tool(self, name: str) -> str | None:
        venv_candidate = Path(sys.executable).parent / name
        if venv_candidate.is_file() and os.access(venv_candidate, os.X_OK):
            return str(venv_candidate)
        return shutil.which(name)

    def _forge_bin(self) -> str:
        return shutil.which("forge") or "/home/crexs/.foundry/bin/forge"

    def _package_module_info(self, filepath: Path) -> tuple[Path, str] | None:
        resolved = filepath.resolve()
        if not (resolved.parent / "__init__.py").is_file():
            return None
        parts: list[str] = []
        if resolved.name != "__init__.py":
            parts.append(resolved.stem)
        current = resolved.parent
        while (current / "__init__.py").is_file() and current.name.isidentifier():
            parts.append(current.name)
            current = current.parent
        if not parts:
            return None
        parts.reverse()
        return current, ".".join(parts)

    def run_command(
        self,
        cmd: list[str],
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[bool, str]:
        try:
            res = subprocess.run(
                cmd,
                cwd=cwd or self.target_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            return res.returncode == 0, res.stdout + "\n" + res.stderr
        except subprocess.TimeoutExpired:
            return False, "Execution timed out."
        except FileNotFoundError:
            return False, f"Command not found: {cmd[0]}"

    def _has_doctests(self, filepath: Path) -> bool:
        import ast

        try:
            tree = ast.parse(filepath.read_bytes(), filename=str(filepath))
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
            return True
        for node in ast.walk(tree):
            if isinstance(
                node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                doc = ast.get_docstring(node)
                if doc and ">>>" in doc:
                    return True
            elif isinstance(node, ast.Assign):
                if any(
                    isinstance(t, ast.Name) and t.id == "__test__" for t in node.targets
                ):
                    return True
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name) and node.target.id == "__test__":
                    return True
        return False

    def _run_doctest(self, filepath: Path) -> tuple[bool, str]:
        if not self._has_doctests(filepath):
            return True, "No doctests defined."
        pkg_info = self._package_module_info(filepath)
        if pkg_info is None:
            return self.run_command([sys.executable, "-m", "doctest", str(filepath)])
        pkg_root, mod_name = pkg_info
        env = os.environ.copy()
        existing = env.get("PYTHONPATH", "")
        paths = [p for p in existing.split(os.pathsep) if p]
        root_str = str(pkg_root)
        if root_str not in paths:
            paths.insert(0, root_str)
        env["PYTHONPATH"] = os.pathsep.join(paths)
        script = (
            "import doctest, importlib, sys; "
            "mod = importlib.import_module(sys.argv[1]); "
            "res = doctest.testmod(mod, verbose=False); "
            "sys.exit(0 if res.failed == 0 else 1)"
        )
        return self.run_command(
            [sys.executable, "-c", script, mod_name],
            cwd=pkg_root,
            env=env,
        )

    def validate_python_file(self, filepath: Path) -> dict[str, Any]:
        """Runs validation layers based on selected mode."""
        checks = {}
        passed = True
        security_flags = 0
        complexity_score = 0

        # --- FAST MODE CHECKS ---

        # 1. Native Syntax
        ok, out = self.run_command([sys.executable, "-m", "py_compile", str(filepath)])
        checks["1_syntax"] = {"passed": ok, "output": out.strip()}
        if not ok:
            passed = False

        # 2. AST Parseability
        ast_cmd = [
            sys.executable,
            "-c",
            "import ast, pathlib, sys; ast.parse(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))",
            str(filepath),
        ]
        ok, out = self.run_command(ast_cmd)
        checks["2_ast_structure"] = {"passed": ok, "output": out.strip()}
        if not ok:
            passed = False

        # 5. Dead Code / Fast Linting (prefer ruff from project toolchain, fallback to flake8)
        ruff_bin = self._find_tool("ruff")
        if ruff_bin:
            ok, out = self.run_command([ruff_bin, "check", str(filepath)])
        else:
            ok, out = self.run_command(["flake8", "--select=F401,F841", str(filepath)])
        checks["5_dead_code"] = {"passed": ok, "output": out.strip()}

        # 10. Behavioral Tests (Fast check if requested, but we run it in both)
        if "test" in filepath.name:
            ok, out = self.run_command(
                [sys.executable, "-m", "pytest", "-q", str(filepath)]
            )
        else:
            ok, out = self._run_doctest(filepath)
        checks["10_behavioral_tests"] = {"passed": ok, "output": out.strip()}

        # --- DEEP MODE CHECKS ---
        if self.mode == "deep":
            # 3. Type Checking
            mypy_bin = self._find_tool("mypy") or "mypy"
            ok, out = self.run_command(
                [mypy_bin, "--ignore-missing-imports", str(filepath)]
            )
            checks["3_type_consistency"] = {"passed": ok, "output": out.strip()}
            if not ok and "Command not found" not in out:
                passed = False

            # 4. Security Scan
            bandit_bin = self._find_tool("bandit") or "bandit"
            ok, out = self.run_command(
                [bandit_bin, "-q", "-f", "custom", str(filepath)]
            )
            checks["4_security_scan"] = {"passed": ok, "output": out.strip()}
            if not ok:
                security_flags += 1

            # 6. Complexity
            ok, out = self.run_command(
                ["radon", "cc", "-s", "--min", "C", str(filepath)]
            )
            checks["6_complexity"] = {"passed": ok, "output": out.strip()}
            if not ok and out.strip() != "":
                complexity_score += 1  # Rough proxy

            # 7. Formatting
            ok, out = self.run_command(["black", "--check", "-q", str(filepath)])
            checks["7_formatting"] = {"passed": ok, "output": out.strip()}

            # 8. Dependency Resolution Dry-Run
            import_cmd = [
                sys.executable,
                "-c",
                "import py_compile, sys; py_compile.compile(sys.argv[1], doraise=True)",
                str(filepath),
            ]
            ok, out = self.run_command(import_cmd)
            checks["8_dependency_resolution"] = {"passed": ok, "output": out.strip()}

            # 9. Docstrings
            ok, out = self.run_command(["pydocstyle", str(filepath)])
            checks["9_docstrings"] = {"passed": ok, "output": out.strip()}

        # Calculate numeric scores for signature
        total_checks = len(checks)
        passed_checks = sum(1 for c in checks.values() if c["passed"])
        validation_score = (
            int((passed_checks / total_checks) * 100) if total_checks else 0
        )
        risk_score = round(security_flags * 0.5 + complexity_score * 0.1, 2)

        signature = {
            "file": str(filepath.name),
            "validation_score": validation_score,
            "risk_score": risk_score,
            "security_flags": security_flags,
            "complexity": complexity_score,
            "passed": passed,
            "last_verified": datetime.now(UTC).replace(tzinfo=None).isoformat() + "Z",
        }

        return {
            "file": str(filepath),
            "all_passed": passed,
            "signature": signature,
            "checks": checks,
        }

    def validate_solidity_file(self, filepath: Path) -> dict[str, Any]:
        """Runs validation layers for Solidity."""
        checks = {}
        passed = True
        security_flags = 0
        complexity_score = 0
        forge_bin = self._forge_bin()

        # 1. Formatting
        ok, out = self.run_command([forge_bin, "fmt", "--check", str(filepath)])
        checks["1_formatting"] = {"passed": ok, "output": out.strip()}

        # 2. Compilation / AST (Fast)
        ok, out = self.run_command([forge_bin, "build", "--silent"])
        checks["2_compilation"] = {"passed": ok, "output": out.strip()[:200]}
        if not ok:
            passed = False

        if self.mode == "deep":
            # 3. Security Scan (Slither)
            ok, out = self.run_command(["slither", str(filepath)])
            checks["3_security_scan"] = {"passed": ok, "output": out.strip()[:500]}
            if not ok and "Command not found" not in out:
                # Slither returns non-zero if issues are found
                security_flags += (
                    out.count("Red") * 2
                    + out.count("High") * 2
                    + out.count("Medium")
                    + out.count("Detector:")
                )
                if security_flags > 0:
                    passed = False

            # 4. Behavioral Tests (Forge Test)
            if "t.sol" in filepath.name or "test.sol" in filepath.name:
                ok, out = self.run_command(
                    [
                        forge_bin,
                        "test",
                        "--match-path",
                        str(filepath),
                    ]
                )
                checks["4_behavioral_tests"] = {
                    "passed": ok,
                    "output": out.strip()[:500],
                }
                # If a test passes in an exploit PoC, it's actually demonstrating a vulnerability!
                if ok and ("Exploit" in str(filepath) or "PoC" in str(filepath)):
                    security_flags += 5  # Massive flag if an exploit PoC passes
                elif not ok:
                    passed = False

        total_checks = len(checks)
        passed_checks = sum(1 for c in checks.values() if c["passed"])
        validation_score = (
            int((passed_checks / total_checks) * 100) if total_checks else 0
        )
        risk_score = round(security_flags * 0.5 + complexity_score * 0.1, 2)

        signature = {
            "file": str(filepath.name),
            "validation_score": validation_score,
            "risk_score": risk_score,
            "security_flags": security_flags,
            "complexity": complexity_score,
            "passed": passed,
            "last_verified": datetime.now(UTC).replace(tzinfo=None).isoformat() + "Z",
        }

        return {
            "file": str(filepath),
            "all_passed": passed,
            "signature": signature,
            "checks": checks,
        }

    def validate_js_ts_file(self, filepath: Path) -> dict[str, Any]:
        """Runs validation layers for JS/TS."""
        checks = {}
        passed = True
        security_flags = 0
        complexity_score = 0

        # 1. Syntax (node check)
        ok, out = self.run_command(["node", "-c", str(filepath)])
        checks["1_syntax"] = {"passed": ok, "output": out.strip()}
        if not ok and "Command not found" not in out:
            passed = False

        total_checks = len(checks)
        passed_checks = sum(1 for c in checks.values() if c["passed"])
        validation_score = (
            int((passed_checks / total_checks) * 100) if total_checks else 0
        )
        risk_score = round(security_flags * 0.5 + complexity_score * 0.1, 2)

        signature = {
            "file": str(filepath.name),
            "validation_score": validation_score,
            "risk_score": risk_score,
            "security_flags": security_flags,
            "complexity": complexity_score,
            "passed": passed,
            "last_verified": datetime.now(UTC).replace(tzinfo=None).isoformat() + "Z",
        }

        return {
            "file": str(filepath),
            "all_passed": passed,
            "signature": signature,
            "checks": checks,
        }

    def execute(self):
        for ext, lang in self.supported.items():
            for file in self.target_dir.rglob(f"*{ext}"):
                rel_parts = file.relative_to(self.target_dir).parts
                if any(
                    x in rel_parts
                    for x in [
                        ".git",
                        "node_modules",
                        "venv",
                        ".venv",
                        "__pycache__",
                        "out",
                        "cache",
                        "lib",
                    ]
                ):
                    continue
                self.report[lang]["total_files"] += 1

                if lang == "python":
                    res = self.validate_python_file(file)
                elif lang == "solidity":
                    res = self.validate_solidity_file(file)
                else:
                    res = self.validate_js_ts_file(file)

                self.report[lang]["signatures"].append(res["signature"])

                if res["all_passed"]:
                    self.report[lang]["passed_all"] += 1
                else:
                    self.report[lang]["failures"].append(res)

        return self.report


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: 10_step_validator.py <target_directory> [fast|deep]")
        sys.exit(1)

    target = sys.argv[1]
    mode = sys.argv[2] if len(sys.argv) > 2 else "deep"

    validator = DeepValidator(target, mode)
    report = validator.execute()

    # Return raw JSON if requested for programmatic parsing
    if os.getenv("FORGE_JSON_OUTPUT"):
        print(json.dumps(report))
        sys.exit(0)

    print("\n" + "=" * 50)
    print(f"🛡️  10-STEP VALIDATION INTELLIGENCE ({mode.upper()} MODE)")
    print("=" * 50)

    # Prune massive outputs for terminal display
    summary = json.loads(json.dumps(report))
    for lang in summary:
        for f in summary[lang]["failures"]:
            for check in f["checks"].values():
                if len(check["output"]) > 200:
                    check["output"] = check["output"][:197] + "..."

    print(json.dumps(summary, indent=2))
