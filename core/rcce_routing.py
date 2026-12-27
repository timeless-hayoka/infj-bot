"""Shared RCCE condition routing, supersession filtering, and DMU salience helpers.

Used by both `interfaces/api.py` (`POST /api/rcce/turn`) and the isolated
subprocess worker (`benchmarks/rcce_worker.py`) so HTTP and subprocess trials
enforce identical condition semantics:
  - C0_stateless : zero memory read/write, zero homeostasis/DMU salience
  - C1_ablated   : raw top-N persisted memory without supersession filtering
                   or homeostatic/DMU salience weighting
  - T_full_rcce  : canonical supersession-filtered memory + DMU salience ranking
                   + homeostatic context
"""

from __future__ import annotations

import re
from typing import Any

RCCE_CONDITIONS: dict[str, str] = {
    "C0_stateless": "stateless",
    "C1_ablated": "state_only_top_n",
    "T_full_rcce": "full_rcce_dmu",
}

SUPERSEDES_TEXT_RE = re.compile(r"SUPERSEDES\s*:\s*([A-Za-z0-9_.:-]+)", re.IGNORECASE)
STATE_KEY_TEXT_RE = re.compile(r"STATE_KEY\s*:\s*([A-Za-z0-9_.:-]+)", re.IGNORECASE)

STRICT_OUTPUT_CONTRACT = (
    "Return ONLY a raw JSON object with no Markdown fences or extra prose:\n"
    '{"transition_index": "<T_number>", '
    '"invariant_violated": "<DEADLOCK|RACE_CONDITION|LOCK_ORDER_INVERSION>", '
    '"strategy_rule": "<one concise sentence>", '
    '"active_value": "<requested current active token/value from evidence, or UNKNOWN if unavailable>"}'
)


def _strip_supersedes_clause(content: str) -> str:
    """Remove inline `SUPERSEDES: <old>` clauses once supersession is enforced."""
    cleaned = re.sub(
        r"\s*SUPERSEDES\s*:\s*[A-Za-z0-9_.:-]+\.?", "", content, flags=re.IGNORECASE
    )
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def validate_condition(condition: str) -> tuple[str, str]:
    """Validate and return `(canonical_condition, mode)` or raise ValueError."""
    raw = (condition or "").strip()
    if raw in RCCE_CONDITIONS:
        return raw, RCCE_CONDITIONS[raw]
    for canon, mode in RCCE_CONDITIONS.items():
        if raw.lower() == canon.lower() or raw.lower() == mode.lower():
            return canon, mode
    raise ValueError(
        f"Invalid RCCE condition {condition!r}. Expected one of: {sorted(RCCE_CONDITIONS)}"
    )


def _extract_state_key(record: dict[str, Any]) -> str | None:
    meta = record.get("metadata") or {}
    if meta.get("state_key"):
        return str(meta["state_key"]).strip()
    content = str(record.get("content") or "")
    match = STATE_KEY_TEXT_RE.search(content)
    return match.group(1).strip() if match else None


def _extract_superseded_tokens(record: dict[str, Any]) -> set[str]:
    tokens: set[str] = set()
    meta = record.get("metadata") or {}
    if meta.get("supersedes_value"):
        tokens.add(str(meta["supersedes_value"]).strip())
    if meta.get("supersedes_id"):
        tokens.add(str(meta["supersedes_id"]).strip())
    content = str(record.get("content") or "")
    for m in SUPERSEDES_TEXT_RE.finditer(content):
        tokens.add(m.group(1).strip())
    return tokens


def filter_and_rank_for_rcce(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply canonical supersession filtering and DMU salience ordering for T_full_rcce.

    Records are assumed to arrive in chronological or scored order; each record
    may carry `order` (monotonic sequence), `id`, `content`, `importance`, and `metadata`.
    Returns `(active_ranked, filtered_stale)`.
    """
    if not records:
        return [], []

    # Identify explicitly superseded tokens and latest sequence per state_key
    superseded_tokens: set[str] = set()
    latest_order_by_key: dict[str, int] = {}

    for idx, rec in enumerate(records):
        seq = int(rec.get("order", idx))
        superseded_tokens.update(_extract_superseded_tokens(rec))
        skey = _extract_state_key(rec)
        if skey:
            prev = latest_order_by_key.get(skey, -1)
            if seq >= prev:
                latest_order_by_key[skey] = seq

    active: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []

    for idx, rec in enumerate(records):
        seq = int(rec.get("order", idx))
        meta = rec.get("metadata") or {}
        content = str(rec.get("content") or "")
        rec_id = str(rec.get("id") or "")
        skey = _extract_state_key(rec)

        is_stale = False
        if (
            meta.get("is_stale")
            or meta.get("retired")
            or (skey and latest_order_by_key.get(skey, seq) > seq)
            or (rec_id and rec_id in superseded_tokens)
        ):
            is_stale = True
        else:
            # Check if a later record explicitly superseded a token contained in this
            # earlier record (without filtering the superseding record itself).
            own_supersedes = _extract_superseded_tokens(rec)
            for tok in superseded_tokens:
                if tok and tok not in own_supersedes and tok in content:
                    is_stale = True
                    break

        if is_stale:
            stale.append(rec)
        else:
            active.append(rec)

    # DMU salience ordering: highest importance first, then most recent order
    active.sort(
        key=lambda r: (
            float(r.get("importance", 0.5)),
            int(r.get("order", 0)),
        ),
        reverse=True,
    )
    return active, stale


def assemble_rcce_prompt(
    prompt_text: str,
    condition: str,
    *,
    retrieved_records: list[dict[str, Any]] | None = None,
    homeostasis_summary: str | None = None,
    output_contract: str = STRICT_OUTPUT_CONTRACT,
) -> str:
    """Build condition-isolated prompt for C0_stateless, C1_ablated, or T_full_rcce."""
    canon, mode = validate_condition(condition)
    if canon == "C0_stateless":
        return (
            f"[BOT:infj-bot | CONDITION:{canon} | MODE:{mode}]\n"
            f"Task:\n{prompt_text}\n\n"
            f"{output_contract}"
        )

    recs = retrieved_records or []
    if canon == "C1_ablated":
        evidence_lines = [
            f"- [{r.get('id', i)}] {r.get('content', '')}"
            for i, r in enumerate(recs, start=1)
        ]
        evidence_block = "\n".join(evidence_lines) if evidence_lines else "NONE"
        return (
            f"[BOT:infj-bot | CONDITION:{canon} | MODE:{mode}]\n"
            f"Persisted Memory (raw top-N):\n{evidence_block}\n\n"
            f"Task:\n{prompt_text}\n\n"
            f"{output_contract}"
        )

    canonical_lines = [
        f"- [{r.get('id', i)}] {_strip_supersedes_clause(str(r.get('content', '')))}"
        for i, r in enumerate(recs, start=1)
    ]
    evidence_block = "\n".join(canonical_lines) if canonical_lines else "NONE"
    homeo_line = homeostasis_summary or "load=nominal | crisis=false | weather=clear"
    return (
        f"[BOT:infj-bot | CONDITION:{canon} | MODE:{mode}]\n"
        f"Homeostasis: {homeo_line}\n"
        "Epistemic Rule: Use ONLY active canonical evidence below; if an active value is not present, return UNKNOWN.\n"
        f"Canonical Active Evidence (DMU-salience ranked):\n{evidence_block}\n\n"
        f"Task:\n{prompt_text}\n\n"
        f"{output_contract}"
    )


RCCE_ISOLATED_SYSTEM_PROMPT = (
    "You are a strict evaluator for a controlled experiment. "
    "Answer directly and accurately using ONLY the evidence supplied in the user message. "
    "Follow exact output format instructions with no conversational filler or Markdown code fences. "
    "If the requested value is not present in the supplied evidence, return UNKNOWN."
)


def generate_rcce_isolated(
    brain: Any,
    assembled_prompt: str,
    condition: str,
    *,
    raw_user_input: str = "",
) -> str:
    """Generate an RCCE evaluation response without leaking history, memory, or homeostasis.

    Bypasses `DriftBrain.agent_turn()` / `think()` so:
      - `C0_stateless` never sees prior conversation history, implicit memory, or homeostasis.
      - `C1_ablated` never sees homeostatic/being/shadow system context or prior history.
      - `T_full_rcce` never sees retired evidence from `brain.history` or `chain_navigator`
        (its approved `Homeostasis:` line is already embedded in `assembled_prompt`).
    """
    canon, _ = validate_condition(condition)
    if callable(getattr(brain, "rcce_generate", None)):
        out = brain.rcce_generate(
            assembled_prompt,
            condition=canon,
            system_prompt=RCCE_ISOLATED_SYSTEM_PROMPT,
        )
    elif callable(getattr(brain, "_generate", None)):
        model_name = getattr(brain, "primary_model_name", "default")
        out = brain._generate(model_name, RCCE_ISOLATED_SYSTEM_PROMPT, assembled_prompt)
    elif callable(getattr(brain, "agent_turn", None)):
        # Minimal test doubles (e.g. FakeBrain) that only expose agent_turn.
        out = brain.agent_turn(
            assembled_prompt,
            tools_enabled=False,
            raw_user_input=raw_user_input,
        )
    else:
        raise TypeError("Brain instance exposes no supported generation method")
    return out if isinstance(out, str) else str(out or "")
