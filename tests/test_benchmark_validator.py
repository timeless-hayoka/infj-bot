from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from benchmarks.validator import (
    DEFAULT_DATASET_PATH,
    run_benchmark_validation,
    validate_dataset,
    validate_dmu_results,
)


def test_default_v2_opaque_dataset_validates_100_percent() -> None:
    report = run_benchmark_validation(dataset_path=DEFAULT_DATASET_PATH)
    assert report["passed"] is True
    assert report["score_pct"] == 100
    assert report["summary"]["failed"] == 0


def test_dataset_validator_catches_label_leakage_and_duplicates(tmp_path: Path) -> None:
    bad_dataset = {
        "dataset_version": "v2_opaque_labels",
        "cases": [
            {
                "case_id": "case-001",
                "session_id": "s1",
                "turn_index": 1,
                "category": "memory",
                "mode": "lexical",
                "query": "Which memory says ALPHA is canonical?",
                "correct_memory_id": "m-gold",
                "expected_answer": "ALPHA",
                "psc_alert_dims": ["memory"],
                "gold_memory_id": "m-gold",
            },
            {
                "case_id": "case-001",
                "session_id": "s1",
                "turn_index": 2,
                "category": "memory",
                "mode": "lexical",
                "query": "Clean query without answer token.",
                "correct_memory_id": "m-gold",
                "expected_answer": "BETA",
                "psc_alert_dims": ["memory"],
                "gold_memory_id": "m-other",
            },
        ],
    }
    ds_path = tmp_path / "bad_dataset.json"
    ds_path.write_text(json.dumps(bad_dataset), encoding="utf-8")

    checks = {c["name"]: c for c in validate_dataset(ds_path)}
    assert checks["dataset:unique_ids"]["ok"] is False
    assert checks["dataset:case_schema"]["ok"] is False
    assert checks["dataset:opaque_no_leakage"]["ok"] is False


def test_dmu_results_and_traces_end_to_end_100_percent(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    bench_script = repo_root / "scripts" / "dmu_retrieval_benchmark.py"
    proc = subprocess.run(
        [
            sys.executable,
            str(bench_script),
            "--cases",
            "8",
            "--output-dir",
            str(tmp_path),
        ],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    results_file = max(tmp_path.glob("dmu_retrieval_results_*.json"))
    traces_dir = tmp_path / "score_traces" / "v2_opaque_labels"

    report = run_benchmark_validation(
        dataset_path=DEFAULT_DATASET_PATH,
        dmu_results_path=results_file,
        traces_dir=traces_dir,
    )
    assert report["passed"] is True
    assert report["score_pct"] == 100
    assert report["summary"]["failed"] == 0


def test_dmu_results_validator_catches_out_of_bounds_metrics(tmp_path: Path) -> None:
    bad_results = {
        "summary": {
            "cases": 4,
            "dataset_version": "v2_opaque_labels",
            "methods": {
                "cosine": {
                    "top1_accuracy": 1.5,
                    "contains_recall": 1.0,
                    "avg_context_chars": 100,
                    "avg_latency_ms": 1.0,
                },
                "recent": {
                    "top1_accuracy": 0.0,
                    "contains_recall": 0.0,
                    "avg_context_chars": 100,
                    "avg_latency_ms": -0.5,
                },
                "dmu": {
                    "top1_accuracy": 0.5,
                    "contains_recall": 0.5,
                    "avg_context_chars": 100,
                    "avg_latency_ms": 1.0,
                },
                "guarded": {
                    "top1_accuracy": 1.0,
                    "contains_recall": 1.0,
                    "avg_context_chars": 100,
                    "avg_latency_ms": 1.0,
                },
                "rrf": {
                    "top1_accuracy": 0.5,
                    "contains_recall": 0.5,
                    "avg_context_chars": 100,
                    "avg_latency_ms": 1.0,
                },
            },
        },
        "results": [{"case_id": f"case-00{i}"} for i in range(1, 5)],
    }
    path = tmp_path / "bad_dmu.json"
    path.write_text(json.dumps(bad_results), encoding="utf-8")

    checks = {c["name"]: c for c in validate_dmu_results(path)}
    assert checks["dmu_results:structure"]["ok"] is True
    assert checks["dmu_results:metrics_bounds"]["ok"] is False


def test_benchmark_validator_cli_json_exit_zero() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-m", "benchmarks.validator", "--json"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["passed"] is True
    assert payload["score_pct"] == 100


def test_dmu_trace_validator_handles_non_dict_decomposition_entry(
    tmp_path: Path,
) -> None:
    results = {
        "summary": {
            "cases": 1,
            "dataset_version": "v2_opaque_labels",
            "methods": {
                m: {
                    "top1_accuracy": 1.0,
                    "contains_recall": 1.0,
                    "avg_context_chars": 100,
                    "avg_latency_ms": 1.0,
                }
                for m in ("cosine", "recent", "dmu", "guarded", "rrf")
            },
        },
        "results": [{"case_id": "case-001"}],
    }
    results_path = tmp_path / "dmu_retrieval_results_test.json"
    results_path.write_text(json.dumps(results), encoding="utf-8")

    traces_root = tmp_path / "traces"
    for method in ("dmu", "guarded", "rrf"):
        mdir = traces_root / method
        mdir.mkdir(parents=True)
        decomps = (
            ["not-a-dict"] if method == "dmu" else [{"rank": 1, "final_dmu_score": 0.9}]
        )
        (mdir / f"case-001_{method}_001.json").write_text(
            json.dumps({"method": method, "decompositions": decomps}),
            encoding="utf-8",
        )

    checks = {
        c["name"]: c for c in validate_dmu_results(results_path, traces_dir=traces_root)
    }
    assert checks["dmu_results:structure"]["ok"] is True
    assert checks["dmu_results:trace_bundles"]["ok"] is False


def test_validators_handle_invalid_utf8_and_missing_drift_sections(
    tmp_path: Path,
) -> None:
    from benchmarks.validator import validate_drift_benchmark_results

    bad_utf8 = tmp_path / "bad_utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe\xfd")
    assert validate_dataset(bad_utf8)[0]["ok"] is False
    assert validate_dmu_results(bad_utf8)[0]["ok"] is False
    assert validate_drift_benchmark_results(bad_utf8)[0]["ok"] is False

    incomplete_drift = tmp_path / "incomplete_drift.json"
    incomplete_drift.write_text(json.dumps({"unexpected": 1}), encoding="utf-8")
    assert validate_drift_benchmark_results(incomplete_drift)[0]["ok"] is False
