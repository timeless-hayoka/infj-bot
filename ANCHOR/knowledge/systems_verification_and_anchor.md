# ANCHOR Evidence-Driven Verification & Restart Continuity

## 1. Core ANCHOR Principle
Nothing counts as verified until an automated, reproducible check passes against isolated fixtures and preserves its raw artifacts. Every check must carry one of four strict verdicts: `verified`, `failed`, `blocked`, or `not_run`. Skipped or errored checks are never reported as passing.

## 2. Seed-and-Kill Restart Harness (`harness/`)
To prove memory persistence survives real process termination rather than in-memory caches:
1. **Seed & Hold (Lifetime 1):** Seed stale rule `v1`, apply correction `v2`, capture pre-kill prompt verbatim + SHA-256, simulate vector-mirror crash drift, then terminate the worker subprocess with `SIGKILL` (`exit_code = -9`).
2. **Cold Boot (Lifetime 2):** Start a fresh OS process (distinct PID), reconcile the vector mirror strictly from SQLite, and dump the entire assembled boot prompt verbatim right before inference.
3. **Diff & Scorecard:** Save unified diffs (`pre_kill` vs. `post_restart`, and `v1` vs. `post_restart`) and store SHA-256 hashes, exit codes, stderr, and verdicts in SQLite `scorecard.db`.

## 3. Matched Baseline Comparisons
Every architectural claim must be tested alongside a matched baseline (such as `sqlite_baseline` in `harness/run_matrix.py` or `NoMemoryAdapter` / `RealChromaRagAdapter` in `DRIFT-COMP-01`) under identical prompts, fixtures, and scoring rules.

## 4. SARIF & Security Pipelines
Static analysis and security findings normalize into SARIF evidence artifacts with explicit severity, file/line anchors, reproduction steps, and fail-closed CI quality gates.
