"""Unit coverage for harness isolation and mirror recovery."""

import json

import pytest

from harness.store import SQLiteAuthoritativeStore, assert_isolated_dir


@pytest.mark.parametrize(
    "env_name", ["DRIFT_OS_ROOT", "ANCHOR_DATA_ROOT", "ANCHOR_VAULT_ROOT"]
)
def test_isolation_rejects_symlink_into_configured_store(
    tmp_path, monkeypatch, env_name
):
    production = tmp_path / "production"
    production.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(production, target_is_directory=True)
    monkeypatch.setenv(env_name, str(production))
    with pytest.raises(ValueError, match="production memory path"):
        assert_isolated_dir(alias / "nested")
    assert not (production / "nested").exists()


@pytest.mark.parametrize("corrupt_mirror", ["{broken", "[]"])
def test_restart_rebuilds_unreadable_mirror_from_sqlite(tmp_path, corrupt_mirror):
    store = SQLiteAuthoritativeStore(tmp_path / "store")
    store.write("one", "policy active value blue", state_key="policy")
    store.mirror_path.write_text(corrupt_mirror, encoding="utf-8")
    restarted = SQLiteAuthoritativeStore(tmp_path / "store")
    report = restarted.last_reconciliation
    assert report.sqlite_rows == report.mirror_after == 1
    assert report.missing_mirror_entries_restored == 1
    assert (
        json.loads(restarted.mirror_path.read_text(encoding="utf-8"))["one"]["content"]
        == "policy active value blue"
    )
    assert [r["id"] for r in restarted.retrieve("policy")["active"]] == ["one"]


def test_retrieval_preserves_equal_version_conflicts_and_filters_distractors(tmp_path):
    store = SQLiteAuthoritativeStore(tmp_path / "store")
    store.write("one", "policy value blue", state_key="policy", version=1)
    store.write("two", "policy value green", state_key="policy", version=1)
    store.write("other", "unrelated words", state_key="other")
    result = store.retrieve("policy", top_k=2)
    assert {r["id"] for r in result["active"]} == {"one", "two"}
    assert [r["id"] for r in result["dropped_distractors"]] == ["other"]
    assert result["stale_filtered"] == []
