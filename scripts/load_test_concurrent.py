#!/usr/bin/env python3
"""Concurrent load verification for HardenedGatewayMiddleware & RateGovernor.

Verifies Track A production audit targets in an isolated temporary directory:
  1. Gateway GLOBAL_CONCURRENCY_CAP == 15 and RateGovernor max_concurrency == 20.
  2. Non-blocking API key verification via asyncio.to_thread + in-memory TTL cache.
  3. Concurrent throughput, p95 latency, peak in-flight concurrency, and zero
     SQLite `OperationalError: database is locked` failures under burst traffic.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import hashlib
import json
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import gateway


def _read_generation_max_concurrency() -> int:
    """Read RateGovernor default max_concurrency directly or via AST if optional deps are absent."""
    try:
        from core.generation import RateGovernor

        gov = RateGovernor(
            providers=[],
            cache_get=lambda _k: None,
            cache_set=lambda _k, _v: None,
        )
        return int(gov.provider_health()["max_concurrency"])
    except ModuleNotFoundError:
        tree = ast.parse(
            (REPO_ROOT / "core" / "generation.py").read_text(encoding="utf-8")
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == "RateGovernor":
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name == "__init__":
                        for arg, default in zip(
                            item.args.kwonlyargs, item.args.kw_defaults, strict=False
                        ):
                            if (
                                arg.arg == "max_concurrency"
                                and isinstance(default, ast.Constant)
                                and isinstance(default.value, int)
                            ):
                                return default.value
        raise RuntimeError(
            "Could not locate RateGovernor.max_concurrency default"
        ) from None


async def _invoke_asgi(
    app: Any,
    *,
    path: str,
    headers: list[tuple[bytes, bytes]],
    client: tuple[str, int] = ("10.0.0.5", 43210),
) -> tuple[int, bytes]:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers,
        "client": client,
        "server": ("testserver", 80),
    }
    received = False

    async def receive() -> dict[str, Any]:
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 500
    body_chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
        elif message["type"] == "http.response.body":
            body_chunks.append(message.get("body", b""))

    await app(scope, receive, send)
    return status_code, b"".join(body_chunks)


def _seed_api_key(db_path: Path, raw_key: str, tier: str = "admin") -> None:
    key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    with sqlite3.connect(str(db_path), timeout=10.0) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO keys (key_prefix, key_hash, tier, created_at, active)
            VALUES (?, ?, ?, ?, 1)
            """,
            (raw_key[:16], key_hash, tier, time.time()),
        )
        conn.commit()


async def run_load_test(
    *,
    total_requests: int = 45,
    simulated_work_ms: float = 25.0,
) -> dict[str, Any]:
    in_flight = 0
    peak_in_flight = 0
    work_seconds = simulated_work_ms / 1000.0

    async def downstream_app(scope: Any, receive: Any, send: Any) -> None:
        nonlocal in_flight, peak_in_flight
        del scope, receive
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        try:
            await asyncio.sleep(work_seconds)
            body = b'{"ok":true}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
        finally:
            in_flight -= 1

    # Verify RateGovernor default cap
    governor_cap = _read_generation_max_concurrency()

    raw_key = "drift_live_loadtest_concurrent_key_001"
    headers = [(b"authorization", f"Bearer {raw_key}".encode("ascii"))]

    original_state = gateway.state_manager
    gateway.state_manager = gateway.GatewayState()
    sqlite_locked_errors = 0
    statuses: dict[int, int] = {}
    latencies_ms: list[float] = []

    try:
        with tempfile.TemporaryDirectory(prefix="drift_gateway_load_") as tmp_dir:
            mw = gateway.HardenedGatewayMiddleware(downstream_app, data_dir=tmp_dir)
            _seed_api_key(mw.db_path, raw_key, tier="admin")

            async def one_request() -> None:
                nonlocal sqlite_locked_errors
                t0 = time.perf_counter()
                try:
                    status, _ = await _invoke_asgi(
                        mw, path="/api/loadtest", headers=headers
                    )
                    statuses[status] = statuses.get(status, 0) + 1
                except sqlite3.OperationalError as exc:
                    if "locked" in str(exc).lower():
                        sqlite_locked_errors += 1
                    raise
                finally:
                    latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            wall_t0 = time.perf_counter()
            await asyncio.gather(*(one_request() for _ in range(total_requests)))
            wall_s = time.perf_counter() - wall_t0

            # Verify invalidation works cleanly
            mw.invalidate_key_cache(raw_key)
            post_invalidation_tier = mw._verify_key(raw_key)

            sorted_lat = sorted(latencies_ms)
            p50_ms = sorted_lat[int(0.50 * (len(sorted_lat) - 1))]
            p95_ms = sorted_lat[int(0.95 * (len(sorted_lat) - 1))]
            max_ms = sorted_lat[-1]

            summary = {
                "total_requests": total_requests,
                "gateway_concurrency_cap": gateway.GLOBAL_CONCURRENCY_CAP,
                "generation_max_concurrency": governor_cap,
                "peak_in_flight": peak_in_flight,
                "statuses": statuses,
                "sqlite_locked_errors": sqlite_locked_errors,
                "auth_db_hits": mw._auth_db_hits,
                "auth_cache_hits": mw._auth_cache_hits,
                "post_invalidation_tier": post_invalidation_tier,
                "wall_seconds": round(wall_s, 4),
                "throughput_rps": round(total_requests / max(wall_s, 1e-6), 2),
                "p50_latency_ms": round(p50_ms, 2),
                "p95_latency_ms": round(p95_ms, 2),
                "max_latency_ms": round(max_ms, 2),
                "passed": (
                    gateway.GLOBAL_CONCURRENCY_CAP == 15
                    and governor_cap == 20
                    and statuses.get(200, 0) == total_requests
                    and sqlite_locked_errors == 0
                    and peak_in_flight <= gateway.GLOBAL_CONCURRENCY_CAP
                    and peak_in_flight >= min(10, total_requests)
                    and mw._auth_cache_hits >= total_requests // 2
                    and post_invalidation_tier == "admin"
                ),
            }
            return summary
    finally:
        gateway.state_manager = original_state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run concurrent gateway & auth TTL cache load verification."
    )
    parser.add_argument("--requests", type=int, default=45)
    parser.add_argument("--work-ms", type=float, default=25.0)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    summary = asyncio.run(
        run_load_test(total_requests=args.requests, simulated_work_ms=args.work_ms)
    )
    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print(f"Total Requests         : {summary['total_requests']}")
        print(
            f"Concurrency Caps       : gateway={summary['gateway_concurrency_cap']} "
            f"generation={summary['generation_max_concurrency']}"
        )
        print(f"Peak In-Flight         : {summary['peak_in_flight']}")
        print(f"HTTP Statuses          : {summary['statuses']}")
        print(
            f"Auth Cache / DB Hits   : cache={summary['auth_cache_hits']} "
            f"db={summary['auth_db_hits']}"
        )
        print(f"SQLite Lock Errors     : {summary['sqlite_locked_errors']}")
        print(
            f"Latency (ms)           : p50={summary['p50_latency_ms']} "
            f"p95={summary['p95_latency_ms']} max={summary['max_latency_ms']}"
        )
        print(f"Throughput             : {summary['throughput_rps']} req/s")
        print(f"Result                 : {'PASS' if summary['passed'] else 'FAIL'}")
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
