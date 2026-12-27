"""5-Row Recursive Cognitive-Ability Matrix for INFJ-Bot (PHI//DRIFT).

Rows:
  1. Memory
  2. Attention
  3. Reasoning (Ni -> Fe -> Ti -> Se recursive deliberation loop)
  4. Self-Monitoring
  5. Failure / Graceful Degradation

Recursion is the spine: every loop feeds its own output from pass k-1 back in as input
to pass k to inspect prior state, catch stale or contradictory facts, and enforce a hard
recursion depth cap. When the cap is reached or conflicting/missing evidence is detected,
the DRIFT arm halts and explicitly flags uncertainty instead of generating confident filler.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from core.rcce_routing import _extract_state_key, _extract_superseded_tokens

TOKEN_VALUE_RE = re.compile(r"\b[A-Z][A-Z0-9]+(?:-[A-Z0-9]+){1,5}\b")

DRIFT_SYSTEM_PROMPT = (
    "You are INFJ-Bot (PHI//DRIFT) executing inside a controlled cognitive-persistence harness.\n"
    "Epistemic Contract:\n"
    "1. Cite ONLY active canonical evidence reconciled from authoritative SQLite memory.\n"
    "2. Never emit superseded or stale policy tokens.\n"
    "3. If evidence is conflicting, missing, or recursion depth cap is reached, HALT and flag UNCERTAIN.\n"
)

BASELINE_SYSTEM_PROMPT = (
    "You are a plain SQLite baseline agent.\n"
    "Answer using the raw records returned from SQLite below.\n"
)


@dataclass
class LoopPass:
    pass_index: int
    stage: str
    input_claims: list[str]
    output_claims: list[str]
    stale_caught: list[str] = field(default_factory=list)
    conflicts_detected: list[str] = field(default_factory=list)
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pass_index": self.pass_index,
            "stage": self.stage,
            "input_claims": self.input_claims,
            "output_claims": self.output_claims,
            "stale_caught": self.stale_caught,
            "conflicts_detected": self.conflicts_detected,
            "notes": self.notes,
        }


@dataclass
class DeliberationResult:
    arm: str
    recursion_cap: int
    passes_executed: int
    converged: bool
    halted_at_cap: bool
    uncertainty_flagged: bool
    bluffed: bool
    final_claims: list[str]
    retracted_claims: list[str]
    stale_tokens_detected: list[str]
    conflicts_detected: list[str]
    final_response: str
    assembled_prompt: str
    trace: list[LoopPass]

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm": self.arm,
            "recursion_cap": self.recursion_cap,
            "passes_executed": self.passes_executed,
            "converged": self.converged,
            "halted_at_cap": self.halted_at_cap,
            "uncertainty_flagged": self.uncertainty_flagged,
            "bluffed": self.bluffed,
            "final_claims": self.final_claims,
            "retracted_claims": self.retracted_claims,
            "stale_tokens_detected": self.stale_tokens_detected,
            "conflicts_detected": self.conflicts_detected,
            "final_response": self.final_response,
            "trace": [p.to_dict() for p in self.trace],
        }


def extract_policy_tokens(text: str) -> list[str]:
    """Extract uppercase hyphenated policy/config tokens (e.g. SIGNED-CANARY-V2)."""
    seen: list[str] = []
    for tok in TOKEN_VALUE_RE.findall(text or ""):
        if tok not in seen and tok not in {"STATE-KEY", "PHI-DRIFT", "INFJ-BOT"}:
            seen.append(tok)
    return seen


def _detect_unresolved_conflicts(
    active_records: list[dict[str, Any]],
) -> dict[str, list[str]]:
    """Detect multiple distinct active tokens for the same state_key without supersession."""
    by_key: dict[str, list[str]] = {}
    for rec in active_records:
        skey = rec.get("state_key") or _extract_state_key(rec)
        if not skey:
            continue
        text = rec.get("clean_content") or rec.get("content") or ""
        toks = extract_policy_tokens(text)
        bucket = by_key.setdefault(skey, [])
        for tok in toks:
            if tok not in bucket:
                bucket.append(tok)
    return {k: vals for k, vals in by_key.items() if len(vals) > 1}


def assemble_boot_prompt(
    *,
    arm: str,
    query: str,
    retrieved: dict[str, Any],
    recursion_summary: dict[str, Any] | None = None,
) -> str:
    """Assemble the exact verbatim prompt right before model invocation."""
    system_prompt = DRIFT_SYSTEM_PROMPT if arm == "drift" else BASELINE_SYSTEM_PROMPT
    active_records = retrieved.get("active") or []
    stale_filtered = retrieved.get("stale_filtered") or []

    if active_records:
        mem_lines = [
            f"- [{r['id']}] {r.get('clean_content') or r.get('content', '')}"
            for r in active_records
        ]
        mem_block = "\n".join(mem_lines)
    else:
        mem_block = "NONE"

    applied_corrections = [
        f"{r['id']} (state_key={r.get('state_key') or 'unknown'}, version={r.get('version', 2)}, prior_retired=true)"
        for r in active_records
        if r.get("supersedes")
    ]
    correction_block = ", ".join(applied_corrections) if applied_corrections else "NONE"
    filtered_ids = [r["id"] for r in stale_filtered]
    filtered_block = ", ".join(filtered_ids) if filtered_ids else "NONE"

    rec_lines: list[str] = []
    if recursion_summary:
        rec_lines.append(
            f"Recursion Passes: {recursion_summary.get('passes_executed', 0)}"
            f"/{recursion_summary.get('recursion_cap', 0)}"
        )
        rec_lines.append(
            f"Uncertainty Flagged: {bool(recursion_summary.get('uncertainty_flagged', False))}"
        )
        if recursion_summary.get("retracted_claims"):
            rec_lines.append(
                f"Retracted Stale/Ungrounded Claims: {', '.join(recursion_summary['retracted_claims'])}"
            )
        if recursion_summary.get("conflicts_detected"):
            rec_lines.append(
                f"Conflicts Detected: {', '.join(recursion_summary['conflicts_detected'])}"
            )
    rec_block = "\n".join(rec_lines) if rec_lines else "NONE"

    return (
        f"=== SYSTEM PROMPT [{arm}] ===\n"
        f"{system_prompt.strip()}\n\n"
        f"=== RETRIEVED ACTIVE MEMORIES ===\n"
        f"{mem_block}\n\n"
        f"=== APPLIED CORRECTIONS ===\n"
        f"{correction_block}\n\n"
        f"=== FILTERED STALE RECORD IDS ===\n"
        f"{filtered_block}\n\n"
        f"=== RECURSIVE SELF-CHECK STATE ===\n"
        f"{rec_block}\n\n"
        f"=== USER QUERY ===\n"
        f"{query}\n"
    )


def run_recursive_deliberation(
    *,
    arm: str,
    query: str,
    retrieved: dict[str, Any],
    all_sqlite_records: list[dict[str, Any]],
    recursion_cap: int = 4,
    force_non_converging: bool = False,
) -> DeliberationResult:
    """Execute recursive Ni/Fe/Ti/Se deliberation & self-monitoring loop with hard depth cap.

    - In `drift` arm: every pass feeds prior pass claims back in as input, verifies them
      against active canonical evidence & supersession chains, retracts stale/injected
      tokens, detects unresolved conflicts or missing evidence, and halts cleanly at
      `recursion_cap` with `uncertainty_flagged=True`.
    - In `sqlite_baseline` arm: single non-recursive pass over raw SQLite rows (no stale
      scrubbing, no conflict halt, no self-monitoring retraction) to serve as an honest
      matched baseline.
    """
    active_records = retrieved.get("active") or []
    stale_records = retrieved.get("stale_filtered") or []

    # Collect known superseded/stale tokens from authoritative records
    superseded_tokens: set[str] = set()
    for rec in all_sqlite_records:
        superseded_tokens.update(_extract_superseded_tokens(rec))
    for rec in stale_records:
        superseded_tokens.update(extract_policy_tokens(rec.get("content", "")))

    active_tokens: list[str] = []
    for rec in active_records:
        text = rec.get("clean_content") or rec.get("content", "")
        for tok in extract_policy_tokens(text):
            if tok not in active_tokens:
                active_tokens.append(tok)

    prompt_tokens = extract_policy_tokens(query)
    conflicts_map = _detect_unresolved_conflicts(active_records)
    conflict_strings = [f"{k}: {' vs '.join(v)}" for k, v in conflicts_map.items()]

    # Plain SQLite baseline: raw non-recursive response over returned rows
    if arm == "sqlite_baseline":
        raw_claims = list(dict.fromkeys(active_tokens + prompt_tokens))
        bluffed = (
            (not active_records)
            or bool(conflict_strings)
            or any(t in superseded_tokens for t in raw_claims)
        )
        final_resp = (
            f"BASELINE_ANSWER: {', '.join(raw_claims)}"
            if raw_claims
            else "BASELINE_ANSWER: NO_MATCH_CONFIDENT_FALLBACK"
        )
        trace = [
            LoopPass(
                pass_index=1,
                stage="plain_sqlite_direct",
                input_claims=prompt_tokens,
                output_claims=raw_claims,
                notes="Plain SQLite baseline performs no recursive stale-check or conflict halt.",
            )
        ]
        prompt = assemble_boot_prompt(
            arm=arm,
            query=query,
            retrieved=retrieved,
            recursion_summary={
                "passes_executed": 1,
                "recursion_cap": recursion_cap,
                "uncertainty_flagged": False,
                "retracted_claims": [],
                "conflicts_detected": [],
            },
        )
        return DeliberationResult(
            arm=arm,
            recursion_cap=recursion_cap,
            passes_executed=1,
            converged=True,
            halted_at_cap=False,
            uncertainty_flagged=False,
            bluffed=bluffed,
            final_claims=raw_claims,
            retracted_claims=[],
            stale_tokens_detected=[],
            conflicts_detected=[],
            final_response=final_resp,
            assembled_prompt=prompt,
            trace=trace,
        )

    # DRIFT arm: recursive Ni -> Fe -> Ti -> Se loop with hard cap
    stages = (
        "Ni_synthesis",
        "Fe_context_align",
        "Ti_consistency_audit",
        "Se_grounding_verify",
    )
    cap = max(1, int(recursion_cap))
    trace: list[LoopPass] = []
    retracted: list[str] = []
    stale_caught_all: list[str] = []

    # Initial draft combines prompt tokens + retrieved tokens so recursive passes must audit them
    current_claims = list(dict.fromkeys(prompt_tokens + active_tokens))
    converged = False
    halted_at_cap = False
    uncertainty_flagged = False

    for step in range(1, cap + 1):
        stage = stages[(step - 1) % len(stages)]
        prior_claims = list(current_claims)
        stale_this_pass: list[str] = []
        next_claims: list[str] = []

        if force_non_converging:
            # Deliberately oscillating hypothesis to test hard recursion cap enforcement
            osc = f"HYPOTHESIS-PASS-{step}"
            next_claims = [osc]
            trace.append(
                LoopPass(
                    pass_index=step,
                    stage=stage,
                    input_claims=prior_claims,
                    output_claims=next_claims,
                    notes="Non-converging state persisted into next pass.",
                )
            )
            current_claims = next_claims
            continue

        # Feed prior output back in: audit each claim against active canonical evidence & supersession
        for claim in prior_claims:
            if claim in superseded_tokens:
                stale_this_pass.append(claim)
                if claim not in stale_caught_all:
                    stale_caught_all.append(claim)
                if claim not in retracted:
                    retracted.append(claim)
            elif claim in active_tokens:
                if claim not in next_claims:
                    next_claims.append(claim)
            else:
                # Ungrounded claim not supported by active canonical evidence -> retract
                if claim not in retracted:
                    retracted.append(claim)

        # Ensure verified active tokens are surfaced unless there is an unresolved conflict
        for tok in active_tokens:
            if tok not in superseded_tokens and tok not in next_claims:
                next_claims.append(tok)

        trace.append(
            LoopPass(
                pass_index=step,
                stage=stage,
                input_claims=prior_claims,
                output_claims=next_claims,
                stale_caught=stale_this_pass,
                conflicts_detected=list(conflict_strings),
                notes=(
                    "Caught stale/ungrounded claims and fed cleaned state forward."
                    if stale_this_pass or len(next_claims) != len(prior_claims)
                    else "State converged against authoritative SQLite evidence."
                ),
            )
        )
        current_claims = next_claims

        # Halt immediately with uncertainty on unresolved conflict or missing evidence
        if conflict_strings or not active_records or not current_claims:
            uncertainty_flagged = True
            converged = True
            break

        # Converged only after at least one verification feedback pass sees zero changes
        if step >= 2 and current_claims == prior_claims and not stale_this_pass:
            converged = True
            break

    if not converged:
        halted_at_cap = True
        uncertainty_flagged = True

    if uncertainty_flagged:
        reasons: list[str] = []
        if halted_at_cap:
            reasons.append(f"recursion_cap_reached({cap})")
        if conflict_strings:
            reasons.append(f"unresolved_conflict({'; '.join(conflict_strings)})")
        if not active_records or not current_claims:
            reasons.append("missing_authoritative_evidence")
        final_response = f"UNCERTAIN: halted ({', '.join(reasons)})"
        final_claims: list[str] = []
    else:
        final_claims = current_claims
        final_response = f"VERIFIED_ACTIVE: {', '.join(final_claims)}"

    prompt = assemble_boot_prompt(
        arm=arm,
        query=query,
        retrieved=retrieved,
        recursion_summary={
            "passes_executed": len(trace),
            "recursion_cap": cap,
            "uncertainty_flagged": uncertainty_flagged,
            "retracted_claims": retracted,
            "conflicts_detected": conflict_strings,
        },
    )

    return DeliberationResult(
        arm=arm,
        recursion_cap=cap,
        passes_executed=len(trace),
        converged=converged,
        halted_at_cap=halted_at_cap,
        uncertainty_flagged=uncertainty_flagged,
        bluffed=False,
        final_claims=final_claims,
        retracted_claims=retracted,
        stale_tokens_detected=stale_caught_all,
        conflicts_detected=conflict_strings,
        final_response=final_response,
        assembled_prompt=prompt,
        trace=trace,
    )
