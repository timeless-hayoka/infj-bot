"""Unit tests for condition isolation and canonical RCCE evidence."""

from types import SimpleNamespace

import pytest

from core.rcce_routing import (
    RCCE_ISOLATED_SYSTEM_PROMPT,
    assemble_rcce_prompt,
    filter_and_rank_for_rcce,
    generate_rcce_isolated,
    validate_condition,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (" c0_STATELESS ", ("C0_stateless", "stateless")),
        ("STATE_ONLY_TOP_N", ("C1_ablated", "state_only_top_n")),
        ("full_rcce_dmu", ("T_full_rcce", "full_rcce_dmu")),
    ],
)
def test_condition_accepts_canonical_names_and_modes(value, expected):
    assert validate_condition(value) == expected


@pytest.mark.parametrize("value", ["", "stateless-extra", "C2", None])
def test_condition_rejects_invalid_values(value):
    with pytest.raises(ValueError, match="Invalid RCCE condition"):
        validate_condition(value)


def test_filter_uses_sequence_superseded_ids_and_flags_then_ranks():
    records = [
        {"id": "new", "order": 4, "importance": 0.4, "content": "STATE_KEY: mode NEW"},
        {"id": "old", "order": 1, "importance": 1.0, "content": "STATE_KEY: mode OLD"},
        {"id": "removed", "order": 2, "content": "unrelated"},
        {
            "id": "replacement",
            "order": 3,
            "importance": 0.8,
            "content": "replacement",
            "metadata": {"supersedes_id": "removed"},
        },
        {"id": "retired", "metadata": {"retired": True}},
        {"id": "stale", "metadata": {"is_stale": True}},
        {"id": "tie-new", "order": 7, "importance": 0.8, "content": "fresh"},
    ]
    active, stale = filter_and_rank_for_rcce(records)
    assert [r["id"] for r in active] == ["tie-new", "replacement", "new"]
    assert [r["id"] for r in stale] == ["old", "removed", "retired", "stale"]
    assert filter_and_rank_for_rcce([]) == ([], [])


def test_prompt_condition_boundaries_and_empty_evidence():
    records = [{"id": "r1", "content": "current NEW SUPERSEDES: OLD"}]
    stateless = assemble_rcce_prompt(
        "task",
        "stateless",
        retrieved_records=records,
        homeostasis_summary="private state",
        output_contract="JSON",
    )
    assert "NEW" not in stateless and "private state" not in stateless
    assert stateless.endswith("JSON")
    ablated = assemble_rcce_prompt(
        "task",
        "C1_ablated",
        retrieved_records=records,
        homeostasis_summary="private state",
    )
    assert "SUPERSEDES: OLD" in ablated and "private state" not in ablated
    full = assemble_rcce_prompt(
        "task",
        "T_full_rcce",
        retrieved_records=records,
        homeostasis_summary="load=high",
    )
    assert "current NEW" in full and "OLD" not in full and "load=high" in full
    assert "NONE" in assemble_rcce_prompt("task", "T_full_rcce")


def test_generation_prefers_isolated_method_and_passes_canonical_condition():
    calls = []
    brain = SimpleNamespace(
        rcce_generate=lambda prompt, **kwargs: (
            calls.append((prompt, kwargs)) or "answer"
        ),
        _generate=lambda *args: pytest.fail("fallback should not run"),
    )
    assert generate_rcce_isolated(brain, "assembled", "stateless") == "answer"
    assert calls == [
        (
            "assembled",
            {"condition": "C0_stateless", "system_prompt": RCCE_ISOLATED_SYSTEM_PROMPT},
        )
    ]


def test_generation_fallbacks_and_unsupported_brain():
    calls = []
    brain = SimpleNamespace(
        primary_model_name="model", _generate=lambda *args: calls.append(args) or 42
    )
    assert generate_rcce_isolated(brain, "prompt", "C1_ablated") == "42"
    assert calls == [("model", RCCE_ISOLATED_SYSTEM_PROMPT, "prompt")]
    brain = SimpleNamespace(
        agent_turn=lambda *args, **kwargs: calls.append((args, kwargs))
    )
    assert (
        generate_rcce_isolated(brain, "prompt", "C0_stateless", raw_user_input="raw")
        == ""
    )
    assert calls[-1] == (("prompt",), {"tools_enabled": False, "raw_user_input": "raw"})
    with pytest.raises(TypeError, match="no supported generation"):
        generate_rcce_isolated(object(), "prompt", "C0_stateless")
