from __future__ import annotations

from pathlib import Path

from drift.core.gen_cache import DiskGenCache
from drift.core.local_llm import OllamaBridge


def test_disk_gen_cache_respects_drift_os_root(tmp_path: Path, monkeypatch) -> None:
    isolated_root = tmp_path / "trial_root"
    monkeypatch.setenv("DRIFT_OS_ROOT", str(isolated_root))

    cache = DiskGenCache()
    try:
        assert cache.path == isolated_root / "drift_gen_cache.sqlite3"
        assert cache.path.exists()
        cache.set("k1", "v1")
        assert cache.get("k1") == "v1"
    finally:
        cache.close()

    # A second isolated DRIFT_OS_ROOT must not see cached entries from the first.
    other_root = tmp_path / "other_trial_root"
    monkeypatch.setenv("DRIFT_OS_ROOT", str(other_root))
    other_cache = DiskGenCache()
    try:
        assert other_cache.path == other_root / "drift_gen_cache.sqlite3"
        assert other_cache.get("k1") is None
    finally:
        other_cache.close()


def test_ollama_bridge_deterministic_env_options(monkeypatch) -> None:
    for key in (
        "DRIFT_LOCAL_TEMPERATURE",
        "DRIFT_LOCAL_SEED",
        "DRIFT_LOCAL_TOP_P",
        "DRIFT_LOCAL_NUM_CTX",
        "DRIFT_LOCAL_NUM_PREDICT",
        "DRIFT_LOCAL_NUM_THREAD",
    ):
        monkeypatch.delenv(key, raising=False)

    assert OllamaBridge._build_options() == {"temperature": 0.7}

    monkeypatch.setenv("DRIFT_LOCAL_TEMPERATURE", "0.0")
    monkeypatch.setenv("DRIFT_LOCAL_SEED", "42")
    monkeypatch.setenv("DRIFT_LOCAL_TOP_P", "1.0")
    monkeypatch.setenv("DRIFT_LOCAL_NUM_CTX", "2048")
    monkeypatch.setenv("DRIFT_LOCAL_NUM_PREDICT", "128")
    monkeypatch.setenv("DRIFT_LOCAL_NUM_THREAD", "4")

    opts = OllamaBridge._build_options(max_tokens=600)
    assert opts == {
        "temperature": 0.0,
        "top_p": 1.0,
        "seed": 42,
        "num_ctx": 2048,
        "num_thread": 4,
        "num_predict": 128,
    }


def test_compact_system_prompt_mode(monkeypatch) -> None:
    from drift.core.brain import DriftBrain

    brain = DriftBrain.__new__(DriftBrain)
    monkeypatch.setenv("DRIFT_COMPACT_SYSTEM_PROMPT", "true")
    compact = brain.get_system_instruction("Return ONLY JSON.")
    assert len(compact) < 300
    assert "Markdown code fences" in compact
    assert "UNKNOWN" in compact


def test_gen_cache_disabled_flag_skips_disk_cache(tmp_path: Path, monkeypatch) -> None:
    from drift.core.brain import DriftBrain

    monkeypatch.setenv("DRIFT_OS_ROOT", str(tmp_path))
    monkeypatch.setenv("DRIFT_GEN_CACHE_ENABLED", "false")
    monkeypatch.setenv("DRIFT_USE_LOCAL_FALLBACK", "true")
    monkeypatch.setenv("DRIFT_PREFER_LOCAL", "true")
    monkeypatch.setenv("DRIFT_USE_OPENAI", "false")
    monkeypatch.setenv("DRIFT_USE_GEMINI", "false")
    monkeypatch.setenv("DRIFT_USE_GROQ", "false")

    # Verify governor cache_get / cache_set no-op when disabled.
    brain = DriftBrain.__new__(DriftBrain)
    brain._disk_cache = DiskGenCache(path=tmp_path / "should_not_write.sqlite3")
    brain._gen_cache = {}
    brain._gen_cache_size = 16
    brain._use_local_fallback = False
    brain._prefer_local = False
    brain.local_bridge = OllamaBridge()
    brain.hf_bridge = None
    brain.primary_model_name = "qwen2.5:1.5b"
    try:
        gov = brain._build_governor()
        gov.cache_set("probe-key", "probe-val")
        assert gov.cache_get("probe-key") is None
        assert brain._gen_cache == {}
        assert brain._disk_cache.get("probe-key") is None
    finally:
        brain._disk_cache.close()
