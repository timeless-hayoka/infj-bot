"""Offline regression checks for the private adapter and ingress throttles."""

import asyncio
import email.utils
import hashlib
import io
import os
import sys
import tempfile
import unittest
import urllib.error
from email.message import Message
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from drift.core import cloud_adapter, gateway, private_mcp

TOKEN = "synthetic-token-for-tests"
HEALTH = b'{"status":"ready","adapter":"drift-readonly-v1"}'
SENSITIVE = "secret-upstream-response"


def http_error(status, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(
        "http://localhost/", status, SENSITIVE, headers, io.BytesIO(SENSITIVE.encode())
    )


class PrivateAdapterTests(unittest.TestCase):
    def call_health(self):
        with patch.dict(
            os.environ, {"DRIFT_PLUGIN_TOKEN": TOKEN, "DRIFT_MCP_MEMORY_READ": "0"}
        ):
            server = private_mcp.create_server()
        return asyncio.run(server.call_tool("drift_health", {}))

    def test_retries_delay_seconds_then_date(self):
        date = email.utils.formatdate(1003, usegmt=True)
        with (
            patch.object(private_mcp.time, "time", return_value=1000),
            patch.object(private_mcp.time, "sleep") as sleep,
            patch.object(private_mcp.urllib.request, "build_opener") as opener,
        ):
            request = opener.return_value.open
            request.side_effect = [
                http_error(429, "2"),
                http_error(429, date),
                io.BytesIO(HEALTH),
            ]
            self.call_health()
            self.assertEqual(request.call_count, 3)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [2, 3])
            self.assertEqual(
                request.call_args.args[0].get_header("Authorization"), f"Bearer {TOKEN}"
            )

    def test_stops_at_attempt_and_wait_limits(self):
        for headers, attempts in [(("0", "0", "0"), 3), (("3", "3"), 2)]:
            with (
                self.subTest(headers=headers),
                patch.object(private_mcp.time, "sleep"),
                patch.object(private_mcp.urllib.request, "build_opener") as opener,
                self.assertLogs(private_mcp.logger, "WARNING") as logs,
            ):
                request = opener.return_value.open
                request.side_effect = [http_error(429, value) for value in headers]
                with self.assertRaisesRegex(Exception, "rate limited"):
                    self.call_health()
                self.assertEqual(request.call_count, attempts)
                self.assertNotIn(SENSITIVE, str(logs.output))
                self.assertNotIn(TOKEN, str(logs.output))

    def test_does_not_retry_auth_redirect_or_unusable_header(self):
        for status, value in (
            (401, "0"),
            (302, "0"),
            (429, None),
            (429, SENSITIVE),
            (429, "60"),
        ):
            with (
                self.subTest(status=status, value=value),
                patch.object(private_mcp.time, "sleep") as sleep,
                patch.object(private_mcp.urllib.request, "build_opener") as opener,
                self.assertLogs(private_mcp.logger, "WARNING") as logs,
            ):
                request = opener.return_value.open
                request.side_effect = http_error(status, value)
                with self.assertRaisesRegex(Exception, "DRIFT adapter") as error:
                    self.call_health()
                request.assert_called_once()
                sleep.assert_not_called()
                self.assertNotIn(SENSITIVE, str(error.exception))
                self.assertNotIn(SENSITIVE, str(logs.output))
                self.assertNotIn(TOKEN, str(logs.output))


class HealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_adapter_health_authenticates_without_loading_memory_or_inference(
        self,
    ):
        with patch.dict(os.environ, {"DRIFT_PLUGIN_TOKEN": TOKEN}):
            app = cloud_adapter.create_app()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            with patch.dict(sys.modules, {"drift.core.mcp_server": None}):
                self.assertEqual((await client.get("/health")).status_code, 401)
                for _ in range(12):
                    response = await client.get(
                        "/health", headers={"Authorization": f"Bearer {TOKEN}"}
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.content, HEALTH)


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limit_sources_and_health_exemption(self):
        app = FastAPI()

        @app.get("/api/health")
        @app.get("/api/work")
        async def ok():
            return {"status": "ok"}

        token = "drift_live_synthetic-test-token"
        headers = {"Authorization": f"Bearer {token}"}
        key_hash = hashlib.sha256(token.encode()).hexdigest()
        for reason in ("token_bucket", "daily_quota", "concurrency_queue"):
            with (
                self.subTest(reason=reason),
                tempfile.TemporaryDirectory() as directory,
                patch.object(gateway, "state_manager", gateway.GatewayState()),
                patch.object(gateway, "QUEUE_TIMEOUT_SECONDS", 0.01),
                patch.dict(os.environ, {"DRIFT_ENV": "test"}),
            ):
                middleware = gateway.HardenedGatewayMiddleware(app, directory)
                state = gateway.state_manager
                if reason == "token_bucket":
                    state.get_bucket(key_hash, "free").tokens = 0
                elif reason == "daily_quota":
                    state.daily_usage[key_hash] = (100, gateway.time.time())
                else:
                    state.global_sem = asyncio.Semaphore(0)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=middleware),
                    base_url="http://test",
                ) as client:
                    with patch.object(middleware, "_verify_key", return_value="free"):
                        before = state.daily_usage.copy()
                        response = await client.get("/api/health", headers=headers)
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(state.daily_usage, before)
                        with self.assertLogs(gateway.logger, "WARNING") as logs:
                            response = await client.get("/api/work", headers=headers)
                self.assertEqual(response.status_code, 429)
                self.assertGreater(int(response.headers["Retry-After"]), 0)
                self.assertIn(reason, str(logs.output))
                self.assertNotIn(token[:15], str(logs.output))


if __name__ == "__main__":
    unittest.main()
