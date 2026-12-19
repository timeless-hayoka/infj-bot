"""Benchmark Validator — schema, integrity, and anti-leakage checks for DRIFT benchmarks.

Validates:
  1. Benchmark datasets (e.g. benchmarks/v2_opaque_labels/dataset.json):
     required fields, unique case IDs, gold/correct ID consistency, and opaque-label
     leakage guards.
  2. DMU retrieval benchmark results JSON + trace bundles produced by
     scripts/dmu_retrieval_benchmark.py.
  3. DRIFT benchmark results JSON payloads (finite metrics, valid structure).
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REQUIRED_CASE_FIELDS = (
    "case_id",
    "session_id",
    "turn_index",
    "category",
    "mode",
    "query",
    "correct_memory_id",
    "expected_answer",
    "psc_alert_dims",
)
EXPECTED_DMU_METHODS = ("cosine", "recent", "dmu", "guarded", "rrf")
EXPECTED_TRACE_METHODS = ("dmu", "guarded", "rrf")
DEFAULT_DATASET_PATH = (
    Path(__file__).resolve().parent / "v2_opaque_labels" / "dataset.json"
)


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _check(
    name: str,
    ok: bool,
    detail: str,
    *,
    errors: list[str] | None = None,
    metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "status": "pass" if ok else "fail",
        "ok": bool(ok),
        "detail": detail,
        "errors": errors or [],
        "metrics": metrics or {},
    }


def validate_dataset(dataset_path: Path | str) -> list[dict[str, Any]]:
    """Validate a benchmark dataset JSON file and return structured checks."""
    path = Path(dataset_path).expanduser().resolve()
    checks: list[dict[str, Any]] = []

    if not path.is_file():
        return [
            _check(
                "dataset:exists",
                False,
                f"Dataset file not found: {path}",
                errors=[f"Missing dataset: {path}"],
            )
        ]

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [
            _check(
                "dataset:parse",
                False,
                f"Failed to parse dataset JSON: {exc}",
                errors=[str(exc)],
            )
        ]

    if not isinstance(payload, dict):
        return [
            _check(
                "dataset:structure",
                False,
                "Dataset root must be a JSON object.",
                errors=["Dataset root is not a JSON object"],
            )
        ]

    dataset_version = str(payload.get("dataset_version", "")).strip()
    cases = payload.get("cases")
    if not dataset_version or not isinstance(cases, list) or not cases:
        checks.append(
            _check(
                "dataset:structure",
                False,
                "Dataset must define non-empty `dataset_version` and `cases` list.",
                errors=["Invalid dataset_version or empty cases list"],
            )
        )
        return checks

    checks.append(
        _check(
            "dataset:structure",
            True,
            f"Loaded {len(cases)} case(s) for dataset_version={dataset_version}.",
            metrics={"dataset_version": dataset_version, "case_count": len(cases)},
        )
    )

    schema_errors: list[str] = []
    seen_ids: set[str] = set()
    duplicate_ids: list[str] = []
    leakage_errors: list[str] = []

    for idx, case in enumerate(cases):
        if not isinstance(case, dict):
            schema_errors.append(f"Case index {idx} is not an object")
            continue

        missing = [f for f in REQUIRED_CASE_FIELDS if f not in case]
        if missing:
            schema_errors.append(
                f"Case index {idx} missing fields: {', '.join(missing)}"
            )
            continue

        case_id = str(case["case_id"]).strip()
        if not case_id:
            schema_errors.append(f"Case index {idx} has empty case_id")
        elif case_id in seen_ids:
            duplicate_ids.append(case_id)
        else:
            seen_ids.add(case_id)

        if not isinstance(case["turn_index"], int) or case["turn_index"] < 1:
            schema_errors.append(f"{case_id}: turn_index must be an integer >= 1")

        for str_field in (
            "session_id",
            "category",
            "mode",
            "query",
            "correct_memory_id",
            "expected_answer",
        ):
            if not isinstance(case[str_field], str) or not case[str_field].strip():
                schema_errors.append(
                    f"{case_id}: {str_field} must be a non-empty string"
                )

        if not isinstance(case["psc_alert_dims"], list) or not case["psc_alert_dims"]:
            schema_errors.append(f"{case_id}: psc_alert_dims must be a non-empty list")

        if (
            "gold_memory_id" in case
            and case["gold_memory_id"] != case["correct_memory_id"]
        ):
            schema_errors.append(
                f"{case_id}: gold_memory_id ({case['gold_memory_id']}) != correct_memory_id ({case['correct_memory_id']})"
            )

        if "opaque" in dataset_version.lower():
            expected = str(case["expected_answer"]).strip()
            query = str(case["query"])
            if expected and re.search(
                rf"\b{re.escape(expected)}\b", query, re.IGNORECASE
            ):
                leakage_errors.append(
                    f"{case_id}: expected_answer `{expected}` leaked in query text"
                )

    checks.append(
        _check(
            "dataset:case_schema",
            len(schema_errors) == 0,
            "All benchmark cases satisfy schema requirements."
            if not schema_errors
            else f"{len(schema_errors)} schema error(s) found.",
            errors=schema_errors,
        )
    )
    checks.append(
        _check(
            "dataset:unique_ids",
            len(duplicate_ids) == 0,
            f"All {len(seen_ids)} case_id values are unique."
            if not duplicate_ids
            else f"Duplicate case_id values: {', '.join(duplicate_ids)}",
            errors=[f"Duplicate case_id: {cid}" for cid in duplicate_ids],
        )
    )
    if "opaque" in dataset_version.lower():
        checks.append(
            _check(
                "dataset:opaque_no_leakage",
                len(leakage_errors) == 0,
                "No expected_answer tokens leaked into opaque benchmark queries."
                if not leakage_errors
                else f"Detected {len(leakage_errors)} label leakage issue(s).",
                errors=leakage_errors,
            )
        )

    return checks


def validate_dmu_results(
    results_json: Path | str,
    *,
    traces_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Validate a DMU retrieval benchmark JSON report and optional trace bundles."""
    path = Path(results_json).expanduser().resolve()
    checks: list[dict[str, Any]] = []

    if not path.is_file():
        return [
            _check(
                "dmu_results:exists",
                False,
                f"DMU results file not found: {path}",
                errors=[f"Missing file: {path}"],
            )
        ]

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [
            _check(
                "dmu_results:parse",
                False,
                f"Failed to parse DMU results JSON: {exc}",
                errors=[str(exc)],
            )
        ]

    summary = payload.get("summary") if isinstance(payload, dict) else None
    methods = summary.get("methods") if isinstance(summary, dict) else None
    if not isinstance(summary, dict) or not isinstance(methods, dict):
        return [
            _check(
                "dmu_results:structure",
                False,
                "DMU results JSON missing `summary.methods`.",
                errors=["Missing summary or summary.methods"],
            )
        ]

    missing_methods = [m for m in EXPECTED_DMU_METHODS if m not in methods]
    cases_count = summary.get("cases")
    results_list = payload.get("results")
    struct_errors: list[str] = []
    if (
        not isinstance(cases_count, int)
        or isinstance(cases_count, bool)
        or cases_count < 1
    ):
        struct_errors.append("summary.cases must be an integer >= 1")
    if missing_methods:
        struct_errors.append(f"Missing ranker methods: {', '.join(missing_methods)}")
    if not isinstance(results_list, list):
        struct_errors.append("results must be a list of case records")
    elif isinstance(cases_count, int) and len(results_list) != cases_count:
        struct_errors.append(
            f"results length ({len(results_list)}) != summary.cases ({cases_count})"
        )
    else:
        for idx, rec in enumerate(results_list):
            if not isinstance(rec, dict) or not str(rec.get("case_id", "")).strip():
                struct_errors.append(
                    f"results[{idx}] must be an object with non-empty case_id"
                )
                break

    checks.append(
        _check(
            "dmu_results:structure",
            len(struct_errors) == 0,
            f"Validated summary for {cases_count} case(s) across {len(methods)} ranker(s)."
            if not struct_errors
            else "; ".join(struct_errors),
            errors=struct_errors,
            metrics={"cases": cases_count, "methods": sorted(methods.keys())},
        )
    )

    metric_errors: list[str] = []
    for method_name, stats in methods.items():
        if not isinstance(stats, dict):
            metric_errors.append(f"{method_name}: stats entry is not an object")
            continue
        for bounded in ("top1_accuracy", "contains_recall"):
            val = stats.get(bounded)
            if not _is_finite_number(val) or not (0.0 <= float(val) <= 1.0):
                metric_errors.append(f"{method_name}.{bounded} out of [0, 1]: {val}")
        for nonneg in ("avg_context_chars", "avg_latency_ms"):
            val = stats.get(nonneg)
            if not _is_finite_number(val) or float(val) < 0.0:
                metric_errors.append(f"{method_name}.{nonneg} must be >= 0: {val}")

    checks.append(
        _check(
            "dmu_results:metrics_bounds",
            len(metric_errors) == 0,
            "All ranker accuracy, recall, context, and latency metrics are finite and in bounds."
            if not metric_errors
            else f"{len(metric_errors)} metric bound violation(s).",
            errors=metric_errors,
        )
    )

    resolved_traces: Path | None = None
    if traces_dir is not None:
        resolved_traces = Path(traces_dir).expanduser().resolve()
    else:
        ds_ver = str(summary.get("dataset_version", "v2_opaque_labels"))
        candidate = path.parent / "score_traces" / ds_ver
        if candidate.is_dir():
            resolved_traces = candidate

    if resolved_traces is not None:
        trace_errors: list[str] = []
        inspected = 0
        for method in EXPECTED_TRACE_METHODS:
            method_dir = resolved_traces / method
            if not method_dir.is_dir():
                trace_errors.append(
                    f"Missing trace directory for method `{method}`: {method_dir}"
                )
                continue
            trace_files = sorted(method_dir.glob(f"case-*_{method}_*.json"))
            if not trace_files:
                trace_errors.append(f"No trace JSON files found in {method_dir}")
                continue
            for tf in trace_files:
                inspected += 1
                try:
                    tpayload = json.loads(tf.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    trace_errors.append(f"{tf.name}: invalid JSON ({exc})")
                    continue
                if not isinstance(tpayload, dict):
                    trace_errors.append(f"{tf.name}: trace root must be a JSON object")
                    continue
                if tpayload.get("method") != method:
                    trace_errors.append(
                        f"{tf.name}: method mismatch ({tpayload.get('method')})"
                    )
                decomps = tpayload.get("decompositions")
                if not isinstance(decomps, list) or not decomps:
                    trace_errors.append(
                        f"{tf.name}: decompositions must be a non-empty list"
                    )
                    continue
                ranks = [d.get("rank") for d in decomps if isinstance(d, dict)]
                if ranks != list(range(1, len(decomps) + 1)):
                    trace_errors.append(
                        f"{tf.name}: non-sequential ranks in decompositions"
                    )
                for d in decomps:
                    if not isinstance(d, dict) or not _is_finite_number(
                        d.get("final_dmu_score")
                    ):
                        trace_errors.append(
                            f"{tf.name}: invalid or non-finite decomposition entry"
                        )
                        break

        checks.append(
            _check(
                "dmu_results:trace_bundles",
                len(trace_errors) == 0,
                f"Validated {inspected} trace bundle(s) across {', '.join(EXPECTED_TRACE_METHODS)}."
                if not trace_errors
                else f"{len(trace_errors)} trace validation error(s).",
                errors=trace_errors,
                metrics={"traces_dir": str(resolved_traces), "inspected": inspected},
            )
        )

    return checks


EXPECTED_DRIFT_SECTIONS = (
    "health",
    "math",
    "consistency",
    "memory",
    "pedi",
    "dii",
    "homeostasis",
)


def validate_drift_benchmark_results(results_json: Path | str) -> list[dict[str, Any]]:
    """Validate a DRIFT benchmark suite JSON artifact."""
    path = Path(results_json).expanduser().resolve()
    if not path.is_file():
        return [
            _check(
                "drift_results:exists",
                False,
                f"DRIFT benchmark file not found: {path}",
                errors=[f"Missing file: {path}"],
            )
        ]

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [
            _check(
                "drift_results:parse",
                False,
                f"Failed to parse DRIFT benchmark JSON: {exc}",
                errors=[str(exc)],
            )
        ]

    if not isinstance(payload, dict) or not payload:
        return [
            _check(
                "drift_results:structure",
                False,
                "DRIFT benchmark JSON must be a non-empty object.",
                errors=["Empty or non-object payload"],
            )
        ]

    section_errors: list[str] = []
    for section in EXPECTED_DRIFT_SECTIONS:
        if section not in payload:
            section_errors.append(f"Missing expected section: {section}")
        elif not isinstance(payload[section], dict):
            section_errors.append(
                f"Section `{section}` must be a JSON object, got {type(payload[section]).__name__}"
            )

    bad_numbers: list[str] = []

    def _walk(node: Any, prefix: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                _walk(v, f"{prefix}.{k}" if prefix else str(k))
        elif isinstance(node, list):
            for i, item in enumerate(node):
                _walk(item, f"{prefix}[{i}]")
        elif isinstance(node, float) and not math.isfinite(node):
            bad_numbers.append(f"{prefix}={node}")

    _walk(payload, "")
    all_errors = section_errors + [f"Non-finite number: {n}" for n in bad_numbers]
    return [
        _check(
            "drift_results:integrity",
            len(all_errors) == 0,
            f"Validated DRIFT benchmark payload ({len(EXPECTED_DRIFT_SECTIONS)} sections, all numeric values finite)."
            if not all_errors
            else f"{len(all_errors)} integrity error(s) in DRIFT benchmark payload.",
            errors=all_errors,
            metrics={"path": str(path), "keys": sorted(payload.keys())},
        )
    ]


def run_benchmark_validation(
    *,
    dataset_path: Path | str | None = DEFAULT_DATASET_PATH,
    dmu_results_path: Path | str | None = None,
    traces_dir: Path | str | None = None,
    drift_results_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run selected benchmark validation checks and compute an overall 0-100 score."""
    checks: list[dict[str, Any]] = []
    if dataset_path is not None:
        checks.extend(validate_dataset(dataset_path))
    if dmu_results_path is not None:
        checks.extend(validate_dmu_results(dmu_results_path, traces_dir=traces_dir))
    if drift_results_path is not None:
        checks.extend(validate_drift_benchmark_results(drift_results_path))

    total = len(checks)
    passed = sum(1 for c in checks if c["ok"])
    failed = total - passed
    score_pct = round((passed / total) * 100) if total else 0

    return {
        "validated_at": datetime.now(UTC).isoformat(),
        "passed": failed == 0 and total > 0,
        "score_pct": score_pct,
        "summary": {
            "total": total,
            "passed": passed,
            "failed": failed,
        },
        "checks": checks,
    }


def _print_text_report(report: dict[str, Any]) -> None:
    label = "PASS" if report["passed"] else "FAIL"
    print(f"DRIFT Benchmark Validator — {label} ({report['score_pct']}%)")
    for check in report["checks"]:
        icon = "[✓]" if check["ok"] else "[✗]"
        print(f"{icon} {check['name']}: {check['detail']}")
        for err in check.get("errors", [])[:5]:
            print(f"    - {err}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate DRIFT benchmark datasets, DMU results, and trace bundles."
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET_PATH,
        help="Path to benchmark dataset JSON (default: benchmarks/v2_opaque_labels/dataset.json).",
    )
    parser.add_argument(
        "--skip-dataset",
        action="store_true",
        help="Skip dataset validation.",
    )
    parser.add_argument(
        "--dmu-results",
        type=Path,
        default=None,
        help="Path to dmu_retrieval_results_*.json to validate.",
    )
    parser.add_argument(
        "--traces-dir",
        type=Path,
        default=None,
        help="Optional directory containing dmu/guarded/rrf trace bundles.",
    )
    parser.add_argument(
        "--drift-results",
        type=Path,
        default=None,
        help="Optional path to drift_benchmark_results_*.json to validate.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    args = parser.parse_args(argv)

    report = run_benchmark_validation(
        dataset_path=None if args.skip_dataset else args.dataset,
        dmu_results_path=args.dmu_results,
        traces_dir=args.traces_dir,
        drift_results_path=args.drift_results,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_text_report(report)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
