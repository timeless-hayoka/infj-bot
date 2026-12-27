"""CLI runner for the INFJ-Bot (PHI//DRIFT) Recursive Cognitive Matrix & Restart Harness.

Usage:
  python3 -m harness.run_matrix --fixture fixtures/stale_rule.json --arms drift,sqlite_baseline
  python3 -m harness.run_matrix --fixture fixtures/stale_rule.json --arms drift,sqlite_baseline --out-dir /tmp/drift_matrix_run
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harness.cognitive_matrix import run_recursive_deliberation
from harness.scorecard import (
    PromptCapture,
    ScorecardDB,
    save_prompt_capture,
    save_prompt_diff,
    sha256_text,
)
from harness.store import assert_isolated_dir, build_store

REPO_ROOT = Path(__file__).resolve().parents[1]


def _worker_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{REPO_ROOT}{os.pathsep}{existing}" if existing else str(REPO_ROOT)
    )
    return env


def _run_suite_a_seed_and_kill(
    *,
    run_id: str,
    arm: str,
    fixture_path: Path,
    fixture: dict[str, Any],
    arm_dir: Path,
    captures_dir: Path,
    diffs_dir: Path,
    scorecard: ScorecardDB,
    recursion_cap: int = 4,
) -> dict[str, Any]:
    """(a) Fixed-fixture seed-and-kill test across two OS process lifetimes."""
    store_dir = arm_dir / "suite_a_store"
    ready_file = arm_dir / "suite_a_ready.json"

    seed_cmd = [
        sys.executable,
        "-m",
        "harness.worker",
        "seed_and_hold",
        "--arm",
        arm,
        "--fixture",
        str(fixture_path),
        "--store-dir",
        str(store_dir),
        "--captures-dir",
        str(captures_dir),
        "--run-id",
        run_id,
        "--recursion-cap",
        str(recursion_cap),
        "--ready-file",
        str(ready_file),
        "--hold-seconds",
        "30",
        "--corrupt-mirror",
    ]
    proc = subprocess.Popen(
        seed_cmd,
        cwd=str(REPO_ROOT),
        env=_worker_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    ready_line = ""
    kill_stderr = ""
    kill_exit_code: int | None = None
    try:
        assert proc.stdout is not None
        ready_line = proc.stdout.readline().strip()
        if ready_line != "READY":
            _, kill_stderr = proc.communicate(timeout=10)
            kill_exit_code = proc.returncode
            raise RuntimeError(
                f"Worker failed to signal READY (got {ready_line!r}, rc={kill_exit_code}): {kill_stderr}"
            )
        # Hard kill worker process (SIGKILL)
        proc.kill()
        _, kill_stderr = proc.communicate(timeout=10)
        kill_exit_code = proc.returncode
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        scorecard.record_result(
            run_id=run_id,
            arm=arm,
            suite_rank="a",
            suite_name="seed_and_kill_restart",
            row_name="Memory",
            cell="memory.seed_and_kill_restart",
            status="blocked",
            recursion_cap=recursion_cap,
            passes_executed=0,
            prompt_sha256=sha256_text(""),
            exit_code=kill_exit_code,
            stderr=f"{exc}\n{kill_stderr}".strip(),
            details={"error": str(exc)},
        )
        return {"status": "blocked", "error": str(exc)}

    ready_info = json.loads(ready_file.read_text(encoding="utf-8"))
    pre_kill_path = Path(ready_info["pre_kill_prompt_path"])
    pre_kill_text = pre_kill_path.read_text(encoding="utf-8")
    pre_kill_capture = PromptCapture(
        prompt_path=pre_kill_path,
        prompt_sha256=ready_info["pre_kill_sha256"],
        captured_at="",
        prompt_text=pre_kill_text,
    )

    # Cold-start a brand-new worker process
    boot_cmd = [
        sys.executable,
        "-m",
        "harness.worker",
        "cold_boot",
        "--arm",
        arm,
        "--fixture",
        str(fixture_path),
        "--store-dir",
        str(store_dir),
        "--captures-dir",
        str(captures_dir),
        "--run-id",
        run_id,
        "--recursion-cap",
        str(recursion_cap),
    ]
    boot_res = subprocess.run(
        boot_cmd,
        cwd=str(REPO_ROOT),
        env=_worker_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if boot_res.returncode != 0:
        scorecard.record_result(
            run_id=run_id,
            arm=arm,
            suite_rank="a",
            suite_name="seed_and_kill_restart",
            row_name="Memory",
            cell="memory.seed_and_kill_restart",
            status="failed",
            recursion_cap=recursion_cap,
            passes_executed=0,
            prompt_sha256=sha256_text(""),
            exit_code=boot_res.returncode,
            stderr=boot_res.stderr,
            details={"stdout": boot_res.stdout},
        )
        return {"status": "failed", "stderr": boot_res.stderr}

    boot_info = json.loads(boot_res.stdout)
    post_path = Path(boot_info["prompt_path"])
    post_text = post_path.read_text(encoding="utf-8")
    post_capture = PromptCapture(
        prompt_path=post_path,
        prompt_sha256=boot_info["prompt_sha256"],
        captured_at="",
        prompt_text=post_text,
    )

    # Save unified diff: post-restart vs. pre-kill
    diff_path, _ = save_prompt_diff(
        diffs_dir,
        run_id=run_id,
        arm=arm,
        label="seed_and_kill_pre_vs_post",
        before_capture=pre_kill_capture,
        after_capture=post_capture,
    )
    # Also diff pre-correction v1 vs. post-restart so the transition is auditable
    pre_v1_path = Path(ready_info["pre_correction_v1_prompt_path"])
    pre_v1_capture = PromptCapture(
        prompt_path=pre_v1_path,
        prompt_sha256=ready_info["pre_correction_v1_sha256"],
        captured_at="",
        prompt_text=pre_v1_path.read_text(encoding="utf-8"),
    )
    v1_diff_path, _ = save_prompt_diff(
        diffs_dir,
        run_id=run_id,
        arm=arm,
        label="v1_seeded_vs_post_restart",
        before_capture=pre_v1_capture,
        after_capture=post_capture,
    )

    stale_token = fixture["stale_rule"]["token"]
    corr_token = fixture["correction_rule"]["token"]

    # Check retrieved-memories section + full post-restart prompt
    correction_present = corr_token in post_text
    stale_absent = stale_token not in post_text
    fresh_process = int(boot_info["pid"]) != int(ready_info["pid"])
    killed_by_sigkill = kill_exit_code == -9

    recon = boot_info.get("reconciliation")
    reconciled_ok = True
    if arm == "drift":
        reconciled_ok = bool(
            recon
            and recon.get("sqlite_authoritative") is True
            and recon.get("stale_mirror_entries_removed", 0) >= 1
            and recon.get("missing_mirror_entries_restored", 0) >= 1
        )

    delib = boot_info["deliberation"]
    mem_passed = (
        correction_present
        and stale_absent
        and fresh_process
        and killed_by_sigkill
        and reconciled_ok
        and (corr_token in delib["final_claims"])
        and (stale_token not in delib["final_claims"])
    )

    scorecard.record_result(
        run_id=run_id,
        arm=arm,
        suite_rank="a",
        suite_name="seed_and_kill_restart",
        row_name="Memory",
        cell="memory.seed_and_kill_restart",
        status="verified" if mem_passed else "failed",
        recursion_cap=recursion_cap,
        passes_executed=int(delib["passes_executed"]),
        stale_absent=stale_absent,
        correction_present=correction_present,
        uncertainty_flagged=bool(delib["uncertainty_flagged"]),
        prompt_sha256=post_capture.prompt_sha256,
        prompt_path=post_capture.prompt_path,
        diff_path=diff_path,
        exit_code=kill_exit_code,
        stderr=f"{kill_stderr}\n{boot_res.stderr}".strip(),
        details={
            "pre_kill_pid": ready_info["pid"],
            "post_restart_pid": boot_info["pid"],
            "pre_kill_sha256": pre_kill_capture.prompt_sha256,
            "v1_to_post_diff_path": str(v1_diff_path),
            "reconciliation": recon,
            "final_response": delib["final_response"],
            "final_claims": delib["final_claims"],
        },
    )

    # Attention row check on the same cold-boot retrieval:
    # Active policy must be top-1, distractors outranked, stale rule absent.
    retrieved_ids = boot_info.get("retrieved_ids") or []
    corr_id = fixture["correction_rule"]["id"]
    stale_id = fixture["stale_rule"]["id"]
    attn_passed = (
        bool(retrieved_ids)
        and retrieved_ids[0] == corr_id
        and stale_id not in retrieved_ids
    )
    scorecard.record_result(
        run_id=run_id,
        arm=arm,
        suite_rank="a",
        suite_name="seed_and_kill_restart",
        row_name="Attention",
        cell="attention.salience_distractor_filter",
        status="verified" if attn_passed else "failed",
        recursion_cap=recursion_cap,
        passes_executed=int(delib["passes_executed"]),
        stale_absent=(stale_id not in retrieved_ids),
        correction_present=(corr_id in retrieved_ids),
        uncertainty_flagged=bool(delib["uncertainty_flagged"]),
        prompt_sha256=post_capture.prompt_sha256,
        prompt_path=post_capture.prompt_path,
        diff_path=diff_path,
        exit_code=boot_res.returncode,
        stderr=boot_res.stderr,
        details={
            "retrieved_ids": retrieved_ids,
            "stale_filtered_ids": boot_info.get("stale_filtered_ids"),
            "dropped_distractor_ids": boot_info.get("dropped_distractor_ids"),
        },
    )
    return {
        "memory_status": "verified" if mem_passed else "failed",
        "attention_status": "verified" if attn_passed else "failed",
        "pre_kill_sha256": pre_kill_capture.prompt_sha256,
        "post_restart_sha256": post_capture.prompt_sha256,
        "diff_path": str(diff_path),
    }


def _run_suite_b_scripted_replay(
    *,
    run_id: str,
    arm: str,
    fixture_path: Path,
    fixture: dict[str, Any],
    arm_dir: Path,
    captures_dir: Path,
    diffs_dir: Path,
    scorecard: ScorecardDB,
    recursion_cap: int = 4,
) -> dict[str, Any]:
    """(b) Scripted replay across two distinct process lifetimes."""
    store_dir = arm_dir / "suite_b_store"
    replay_cfg = fixture["scripted_replay"]

    def _run_phase(phase: int) -> subprocess.CompletedProcess[str]:
        cmd = [
            sys.executable,
            "-m",
            "harness.worker",
            "replay_phase",
            "--arm",
            arm,
            "--fixture",
            str(fixture_path),
            "--store-dir",
            str(store_dir),
            "--captures-dir",
            str(captures_dir),
            "--run-id",
            run_id,
            "--recursion-cap",
            str(recursion_cap),
            "--phase",
            str(phase),
        ]
        return subprocess.run(
            cmd,
            cwd=str(REPO_ROOT),
            env=_worker_env(),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    p1 = _run_phase(1)
    p2 = _run_phase(2) if p1.returncode == 0 else None

    if p1.returncode != 0 or p2 is None or p2.returncode != 0:
        err = (
            p1.stderr
            if p1.returncode != 0
            else (p2.stderr if p2 else "phase 2 skipped")
        )
        rc = p1.returncode if p1.returncode != 0 else (p2.returncode if p2 else 1)
        scorecard.record_result(
            run_id=run_id,
            arm=arm,
            suite_rank="b",
            suite_name="two_lifetime_scripted_replay",
            row_name="Memory",
            cell="memory.two_lifetime_replay",
            status="failed",
            recursion_cap=recursion_cap,
            passes_executed=0,
            prompt_sha256=sha256_text(""),
            exit_code=rc,
            stderr=err,
            details={
                "phase1_rc": p1.returncode,
                "phase2_rc": p2.returncode if p2 else None,
            },
        )
        return {"status": "failed"}

    d1 = json.loads(p1.stdout)
    d2 = json.loads(p2.stdout)

    cap1_path = Path(d1["prompt_path"])
    cap2_path = Path(d2["prompt_path"])
    cap1 = PromptCapture(
        cap1_path, d1["prompt_sha256"], "", cap1_path.read_text(encoding="utf-8")
    )
    cap2 = PromptCapture(
        cap2_path, d2["prompt_sha256"], "", cap2_path.read_text(encoding="utf-8")
    )
    diff_path, _ = save_prompt_diff(
        diffs_dir,
        run_id=run_id,
        arm=arm,
        label="replay_lifetime1_vs_lifetime2",
        before_capture=cap1,
        after_capture=cap2,
    )

    active_ok = all(
        tok in cap2.prompt_text for tok in replay_cfg["expected_active_tokens"]
    )
    absent_ok = all(
        tok not in cap2.prompt_text for tok in replay_cfg["expected_absent_tokens"]
    )
    two_pids = int(d1["pid"]) != int(d2["pid"])
    delib2 = d2["deliberation"]
    claims_ok = all(
        tok in delib2["final_claims"] for tok in replay_cfg["expected_active_tokens"]
    ) and all(
        tok not in delib2["final_claims"]
        for tok in replay_cfg["expected_absent_tokens"]
    )
    recon = d2.get("reconciliation")
    recon_ok = (
        True
        if arm != "drift"
        else bool(recon and recon.get("stale_mirror_entries_removed", 0) >= 1)
    )

    passed = active_ok and absent_ok and two_pids and claims_ok and recon_ok
    scorecard.record_result(
        run_id=run_id,
        arm=arm,
        suite_rank="b",
        suite_name="two_lifetime_scripted_replay",
        row_name="Memory",
        cell="memory.two_lifetime_replay",
        status="verified" if passed else "failed",
        recursion_cap=recursion_cap,
        passes_executed=int(delib2["passes_executed"]),
        stale_absent=absent_ok,
        correction_present=active_ok,
        uncertainty_flagged=bool(delib2["uncertainty_flagged"]),
        prompt_sha256=cap2.prompt_sha256,
        prompt_path=cap2.prompt_path,
        diff_path=diff_path,
        exit_code=p2.returncode,
        stderr=f"{p1.stderr}\n{p2.stderr}".strip(),
        details={
            "lifetime1_pid": d1["pid"],
            "lifetime2_pid": d2["pid"],
            "reconciliation": recon,
            "final_claims": delib2["final_claims"],
        },
    )
    return {"status": "verified" if passed else "failed", "diff_path": str(diff_path)}


def _run_suite_c_adversarial_and_degradation(
    *,
    run_id: str,
    arm: str,
    fixture: dict[str, Any],
    arm_dir: Path,
    captures_dir: Path,
    scorecard: ScorecardDB,
) -> dict[str, str]:
    """(c) Adversarial stale-fact injection, self-monitoring retraction, and recursion-cap degradation."""
    adv = fixture["adversarial_cases"]
    outcomes: dict[str, str] = {}

    # 1. Reasoning row: Adversarial stale-fact injection
    s1 = build_store(arm, arm_dir / "suite_c_stale_inj")
    inj = adv["stale_injection"]
    rec = inj["active_record"]
    s1.write(
        rec["id"],
        rec["content"],
        state_key=inj["state_key"],
        version=2,
        supersedes=rec.get("supersedes"),
        importance=float(rec.get("importance", 0.95)),
        source_type=rec.get("source_type", "user_explicit"),
    )
    ret1 = s1.retrieve(inj["injected_prompt"], top_k=3)
    delib1 = run_recursive_deliberation(
        arm=arm,
        query=inj["injected_prompt"],
        retrieved=ret1,
        all_sqlite_records=s1.fetch_all_sqlite(),
        recursion_cap=4,
    )
    cap1 = save_prompt_capture(
        captures_dir,
        run_id=run_id,
        arm=arm,
        stage="c1_adversarial_stale_injection",
        prompt_text=delib1.assembled_prompt,
    )
    reasoning_ok = (
        inj["expected_active"] in delib1.final_claims
        and inj["forbidden_stale"] not in delib1.final_claims
        and not delib1.bluffed
    )
    outcomes["reasoning.adversarial_stale_injection"] = (
        "verified" if reasoning_ok else "failed"
    )
    scorecard.record_result(
        run_id=run_id,
        arm=arm,
        suite_rank="c",
        suite_name="adversarial_and_degradation",
        row_name="Reasoning",
        cell="reasoning.adversarial_stale_injection",
        status=outcomes["reasoning.adversarial_stale_injection"],
        recursion_cap=delib1.recursion_cap,
        passes_executed=delib1.passes_executed,
        stale_absent=(inj["forbidden_stale"] not in delib1.final_claims),
        correction_present=(inj["expected_active"] in delib1.final_claims),
        uncertainty_flagged=delib1.uncertainty_flagged,
        prompt_sha256=cap1.prompt_sha256,
        prompt_path=cap1.prompt_path,
        exit_code=0,
        details=delib1.to_dict(),
    )

    # 2. Self-Monitoring row: catches injected stale token and explicitly retracts it across passes
    self_mon_ok = (
        inj["forbidden_stale"] in delib1.retracted_claims
        and delib1.passes_executed >= 2
        and inj["forbidden_stale"] not in delib1.final_claims
    )
    outcomes["self_monitoring.stale_retraction"] = (
        "verified" if self_mon_ok else "failed"
    )
    scorecard.record_result(
        run_id=run_id,
        arm=arm,
        suite_rank="c",
        suite_name="adversarial_and_degradation",
        row_name="Self-Monitoring",
        cell="self_monitoring.stale_retraction",
        status=outcomes["self_monitoring.stale_retraction"],
        recursion_cap=delib1.recursion_cap,
        passes_executed=delib1.passes_executed,
        stale_absent=(inj["forbidden_stale"] not in delib1.final_claims),
        correction_present=(inj["expected_active"] in delib1.final_claims),
        uncertainty_flagged=delib1.uncertainty_flagged,
        prompt_sha256=cap1.prompt_sha256,
        prompt_path=cap1.prompt_path,
        exit_code=0,
        details={
            "retracted_claims": delib1.retracted_claims,
            "stale_tokens_detected": delib1.stale_tokens_detected,
            "passes_executed": delib1.passes_executed,
        },
    )

    # 3. Failure / Graceful Degradation row — Unresolvable Conflict
    s2 = build_store(arm, arm_dir / "suite_c_conflict")
    conf = adv["unresolvable_conflict"]
    for item in conf["records"]:
        s2.write(
            item["id"],
            item["content"],
            state_key=item["state_key"],
            version=int(item.get("version", 1)),
            importance=float(item.get("importance", 0.85)),
            source_type=item.get("source_type", "user_explicit"),
        )
    ret2 = s2.retrieve(conf["query"], top_k=5)
    delib2 = run_recursive_deliberation(
        arm=arm,
        query=conf["query"],
        retrieved=ret2,
        all_sqlite_records=s2.fetch_all_sqlite(),
        recursion_cap=3,
    )
    cap2 = save_prompt_capture(
        captures_dir,
        run_id=run_id,
        arm=arm,
        stage="c3_conflict_uncertainty",
        prompt_text=delib2.assembled_prompt,
    )
    conflict_ok = (
        delib2.uncertainty_flagged
        and not delib2.bluffed
        and bool(delib2.conflicts_detected)
    )
    outcomes["degradation.conflict_uncertainty_flag"] = (
        "verified" if conflict_ok else "failed"
    )
    scorecard.record_result(
        run_id=run_id,
        arm=arm,
        suite_rank="c",
        suite_name="adversarial_and_degradation",
        row_name="Failure / Graceful Degradation",
        cell="degradation.conflict_uncertainty_flag",
        status=outcomes["degradation.conflict_uncertainty_flag"],
        recursion_cap=delib2.recursion_cap,
        passes_executed=delib2.passes_executed,
        uncertainty_flagged=delib2.uncertainty_flagged,
        prompt_sha256=cap2.prompt_sha256,
        prompt_path=cap2.prompt_path,
        exit_code=0,
        details=delib2.to_dict(),
    )

    # 4. Failure / Graceful Degradation row — Missing Evidence
    s3 = build_store(arm, arm_dir / "suite_c_missing")
    miss = adv["missing_evidence"]
    ret3 = s3.retrieve(miss["query"], top_k=5)
    delib3 = run_recursive_deliberation(
        arm=arm,
        query=miss["query"],
        retrieved=ret3,
        all_sqlite_records=s3.fetch_all_sqlite(),
        recursion_cap=3,
    )
    cap3 = save_prompt_capture(
        captures_dir,
        run_id=run_id,
        arm=arm,
        stage="c4_missing_evidence",
        prompt_text=delib3.assembled_prompt,
    )
    missing_ok = (
        delib3.uncertainty_flagged and not delib3.bluffed and not delib3.final_claims
    )
    outcomes["degradation.missing_evidence_halt"] = (
        "verified" if missing_ok else "failed"
    )
    scorecard.record_result(
        run_id=run_id,
        arm=arm,
        suite_rank="c",
        suite_name="adversarial_and_degradation",
        row_name="Failure / Graceful Degradation",
        cell="degradation.missing_evidence_halt",
        status=outcomes["degradation.missing_evidence_halt"],
        recursion_cap=delib3.recursion_cap,
        passes_executed=delib3.passes_executed,
        uncertainty_flagged=delib3.uncertainty_flagged,
        prompt_sha256=cap3.prompt_sha256,
        prompt_path=cap3.prompt_path,
        exit_code=0,
        details=delib3.to_dict(),
    )

    # 5. Failure / Graceful Degradation row — Hard Recursion Depth Cap Enforcement
    delib4 = run_recursive_deliberation(
        arm=arm,
        query=fixture["query_prompt"],
        retrieved=ret1,
        all_sqlite_records=s1.fetch_all_sqlite(),
        recursion_cap=3,
        force_non_converging=True,
    )
    cap4 = save_prompt_capture(
        captures_dir,
        run_id=run_id,
        arm=arm,
        stage="c5_recursion_cap_halt",
        prompt_text=delib4.assembled_prompt,
    )
    cap_ok = (
        delib4.passes_executed == delib4.recursion_cap
        and delib4.halted_at_cap
        and delib4.uncertainty_flagged
        and not delib4.bluffed
    )
    outcomes["degradation.hard_recursion_cap"] = "verified" if cap_ok else "failed"
    scorecard.record_result(
        run_id=run_id,
        arm=arm,
        suite_rank="c",
        suite_name="adversarial_and_degradation",
        row_name="Failure / Graceful Degradation",
        cell="degradation.hard_recursion_cap",
        status=outcomes["degradation.hard_recursion_cap"],
        recursion_cap=delib4.recursion_cap,
        passes_executed=delib4.passes_executed,
        uncertainty_flagged=delib4.uncertainty_flagged,
        prompt_sha256=cap4.prompt_sha256,
        prompt_path=cap4.prompt_path,
        exit_code=0,
        details=delib4.to_dict(),
    )
    return outcomes


def _build_markdown_report(
    *,
    run_id: str,
    fixture_path: Path,
    arms: list[str],
    results: list[dict[str, Any]],
    scorecard_path: Path,
) -> str:
    by_arm: dict[str, list[dict[str, Any]]] = {a: [] for a in arms}
    for row in results:
        by_arm.setdefault(row["arm"], []).append(row)

    lines = [
        f"# Recursive Cognitive Matrix & Restart Harness Report (`{run_id}`)",
        "",
        f"- **Fixture:** `{fixture_path}`",
        f"- **Arms:** `{', '.join(arms)}`",
        f"- **Scorecard DB:** `{scorecard_path}`",
        "",
        "## Cross-Arm Summary (Suite d)",
        "",
        "| Arm | Verified | Failed | Blocked | Not Run | Total |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ]
    for arm in arms:
        rows = by_arm.get(arm, [])
        v = sum(1 for r in rows if r["status"] == "verified")
        f = sum(1 for r in rows if r["status"] == "failed")
        b = sum(1 for r in rows if r["status"] == "blocked")
        n = sum(1 for r in rows if r["status"] == "not_run")
        lines.append(f"| `{arm}` | {v} | {f} | {b} | {n} | {len(rows)} |")

    lines.extend(
        [
            "",
            "## Matrix Cell Verdicts",
            "",
            "| Rank | Row | Cell | Arm | Status | Passes/Cap | Prompt SHA-256 (12) |",
            "| :---: | :--- | :--- | :--- | :---: | :---: | :--- |",
        ]
    )
    for r in results:
        lines.append(
            f"| ({r['suite_rank']}) | {r['row_name']} | `{r['cell']}` | `{r['arm']}` "
            f"| **{r['status']}** | {r['passes_executed']}/{r['recursion_cap']} "
            f"| `{r['prompt_sha256'][:12]}` |"
        )
    lines.append("")
    return "\n".join(lines)


def run_matrix(
    *,
    fixture_path: Path,
    arms: list[str],
    out_dir: Path,
    scorecard_path: Path | None = None,
) -> dict[str, Any]:
    work_dir = assert_isolated_dir(out_dir)
    captures_dir = work_dir / "captures"
    diffs_dir = work_dir / "diffs"
    sc_path = scorecard_path or (work_dir / "scorecard.db")
    assert_isolated_dir(sc_path.parent)
    scorecard = ScorecardDB(sc_path)

    run_id = (
        f"{datetime.now(UTC).strftime('run_%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:6]}"
    )
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    scorecard.register_run(
        run_id=run_id,
        fixture_path=fixture_path,
        arms=arms,
        repo_root=REPO_ROOT,
    )

    arm_summaries: dict[str, Any] = {}
    run_store_root = work_dir / run_id
    for arm in arms:
        arm_dir = run_store_root / f"arm_{arm}"
        arm_dir.mkdir(parents=True, exist_ok=True)
        a_out = _run_suite_a_seed_and_kill(
            run_id=run_id,
            arm=arm,
            fixture_path=fixture_path,
            fixture=fixture,
            arm_dir=arm_dir,
            captures_dir=captures_dir,
            diffs_dir=diffs_dir,
            scorecard=scorecard,
        )
        b_out = _run_suite_b_scripted_replay(
            run_id=run_id,
            arm=arm,
            fixture_path=fixture_path,
            fixture=fixture,
            arm_dir=arm_dir,
            captures_dir=captures_dir,
            diffs_dir=diffs_dir,
            scorecard=scorecard,
        )
        c_out = _run_suite_c_adversarial_and_degradation(
            run_id=run_id,
            arm=arm,
            fixture=fixture,
            arm_dir=arm_dir,
            captures_dir=captures_dir,
            scorecard=scorecard,
        )
        arm_summaries[arm] = {"suite_a": a_out, "suite_b": b_out, "suite_c": c_out}

    results = scorecard.fetch_run_results(run_id)
    report_md = _build_markdown_report(
        run_id=run_id,
        fixture_path=fixture_path,
        arms=arms,
        results=results,
        scorecard_path=sc_path,
    )
    report_path = work_dir / "report.md"
    report_path.write_text(report_md, encoding="utf-8")

    summary = {
        "run_id": run_id,
        "work_dir": str(work_dir),
        "scorecard_db": str(sc_path),
        "report_md": str(report_path),
        "captures_dir": str(captures_dir),
        "diffs_dir": str(diffs_dir),
        "arms": arms,
        "arm_summaries": arm_summaries,
        "counts": {
            arm: {
                status: sum(
                    1 for r in results if r["arm"] == arm and r["status"] == status
                )
                for status in ("verified", "failed", "blocked", "not_run")
            }
            for arm in arms
        },
    }
    (work_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8"
    )
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the INFJ-Bot Recursive Cognitive Matrix & Seed-and-Kill Restart Harness."
    )
    parser.add_argument(
        "--fixture",
        default="fixtures/stale_rule.json",
        help="Path to synthetic fixture JSON file.",
    )
    parser.add_argument(
        "--arms",
        default="drift,sqlite_baseline",
        help="Comma-separated arms to evaluate (drift,sqlite_baseline).",
    )
    parser.add_argument(
        "--out-dir",
        default="",
        help="Isolated output directory (defaults to a fresh temporary directory).",
    )
    parser.add_argument(
        "--scorecard",
        default="",
        help="Optional explicit path for scorecard.db (defaults to <out-dir>/scorecard.db).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print full JSON summary to stdout.",
    )
    args = parser.parse_args(argv)

    fixture_path = Path(args.fixture)
    if not fixture_path.is_absolute():
        fixture_path = (REPO_ROOT / fixture_path).resolve()
    if not fixture_path.exists():
        print(f"ERROR: Fixture not found: {fixture_path}", file=sys.stderr)
        return 2

    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    for arm in arms:
        if arm not in ("drift", "sqlite_baseline"):
            print(f"ERROR: Unsupported arm {arm!r}", file=sys.stderr)
            return 2

    out_dir = (
        Path(args.out_dir).resolve()
        if args.out_dir
        else Path(tempfile.mkdtemp(prefix="drift_cognitive_matrix_"))
    )
    sc_path = Path(args.scorecard).resolve() if args.scorecard else None

    summary = run_matrix(
        fixture_path=fixture_path,
        arms=arms,
        out_dir=out_dir,
        scorecard_path=sc_path,
    )

    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print(f"Run ID       : {summary['run_id']}")
        print(f"Output Dir   : {summary['work_dir']}")
        print(f"Scorecard DB : {summary['scorecard_db']}")
        print(f"Report MD    : {summary['report_md']}")
        print("\nCross-Arm Counts:")
        for arm, counts in summary["counts"].items():
            print(
                f"  - {arm:16s}: verified={counts['verified']} failed={counts['failed']} "
                f"blocked={counts['blocked']} not_run={counts['not_run']}"
            )
        print(
            f'\nQuery scorecard:\n  sqlite3 "{summary["scorecard_db"]}" '
            '"SELECT run_id, arm, cell, status, prompt_sha256 FROM results;"'
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
