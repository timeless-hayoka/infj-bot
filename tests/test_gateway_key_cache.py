"""Tests for gateway key cache expiration and explicit invalidation."""

import hashlib
import sqlite3

import pytest

import core.gateway as gateway


def add_key(middleware, key, tier="free"):
    with sqlite3.connect(middleware.db_path) as conn:
        conn.execute(
            "INSERT INTO keys (key_prefix, key_hash, tier, created_at) VALUES (?, ?, ?, ?)",
            (key[:12], hashlib.sha256(key.encode()).hexdigest(), tier, 0),
        )


def update_key(middleware, key, *, tier, active=1):
    with sqlite3.connect(middleware.db_path) as conn:
        conn.execute(
            "UPDATE keys SET tier = ?, active = ? WHERE key_hash = ?",
            (tier, active, hashlib.sha256(key.encode()).hexdigest()),
        )


def test_cache_expires_at_ttl_boundary_and_sees_revocation(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(gateway.time, "monotonic", lambda: clock[0])
    middleware = gateway.HardenedGatewayMiddleware(
        None, str(tmp_path), key_cache_ttl=10
    )
    key = "drift_live_test_key"
    add_key(middleware, key)
    assert middleware._verify_key(key) == "free"
    update_key(middleware, key, tier="pro", active=0)
    clock[0] = 109.999
    assert middleware._verify_key(key) == "free"
    clock[0] = 110.0
    assert middleware._verify_key(key) is None
    assert (middleware._auth_db_hits, middleware._auth_cache_hits) == (2, 1)


def test_invalidation_for_one_key_and_all_keys(tmp_path):
    middleware = gateway.HardenedGatewayMiddleware(None, str(tmp_path))
    first, second = "drift_live_first", "drift_live_second"
    for key in (first, second):
        add_key(middleware, key)
        assert middleware._verify_key(key) == "free"
        update_key(middleware, key, tier="pro")
    middleware.invalidate_key_cache(first)
    assert middleware._verify_key(first) == "pro"
    assert middleware._verify_key(second) == "free"
    middleware.invalidate_key_cache()
    assert middleware._verify_key(second) == "pro"


@pytest.mark.parametrize("ttl", [0, -1])
def test_disabled_cache_and_invalid_keys(tmp_path, ttl):
    middleware = gateway.HardenedGatewayMiddleware(
        None, str(tmp_path), key_cache_ttl=ttl
    )
    key = "drift_live_test_key"
    assert middleware._verify_key("wrong_prefix") is None
    assert middleware._auth_db_hits == 0
    assert middleware._verify_key(key) is None
    add_key(middleware, key)
    assert middleware._verify_key(key) == "free"
    update_key(middleware, key, tier="pro")
    assert middleware._verify_key(key) == "pro"
    assert middleware._auth_cache_hits == 0


def test_cache_capacity_evicts_oldest_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "_MAX_KEY_CACHE_ENTRIES", 2)
    middleware = gateway.HardenedGatewayMiddleware(None, str(tmp_path))
    keys = ["drift_live_one", "drift_live_two", "drift_live_three"]
    for key in keys:
        add_key(middleware, key)
        assert middleware._verify_key(key) == "free"
    update_key(middleware, keys[0], tier="pro")
    assert middleware._verify_key(keys[0]) == "pro"
    assert len(middleware._key_cache) == 2
