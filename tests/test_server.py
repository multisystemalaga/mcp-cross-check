import json
from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from mcp_cross_check import __version__
from mcp_cross_check.client import CrossCheckClient, ReviewerConfig
from mcp_cross_check.prompts import (
    AUDIT_DIFF_SYSTEM,
    REVIEW_PLAN_SYSTEM,
    VERIFY_INVARIANTS_SYSTEM,
)
from mcp_cross_check.server import MCPCrossCheckServer


ROOT = Path(__file__).resolve().parents[1]
MARCH = "2025-03-26"
NOVEMBER = "2024-11-05"


def request(method, params=None, request_id=1):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def initialize(version=MARCH):
    return request("initialize", {
        "protocolVersion": version,
        "capabilities": {},
        "clientInfo": {"name": "offline-test", "version": "1.0"},
    })


def call_tool(name, arguments, request_id=2):
    return request("tools/call", {"name": name, "arguments": arguments}, request_id)


def invoke_cli(*flags, stdin="", config=None):
    environment = {
        name: value for name, value in os.environ.items()
        if not name.startswith("CROSS_CHECK_")
    }
    environment["PYTHONPATH"] = str(ROOT / "src")
    environment.update(config or {})
    return subprocess.run(
        [sys.executable, "-m", "mcp_cross_check.server", *flags],
        cwd=ROOT, env=environment, input=stdin, text=True,
        capture_output=True, timeout=10,
    )


class ProtocolTests(unittest.TestCase):
    def test_negotiates_supported_versions_and_advertises_tools(self):
        for requested, expected in ((MARCH, MARCH), (NOVEMBER, NOVEMBER), ("2099-01-01", MARCH)):
            with self.subTest(version=requested):
                message = MCPCrossCheckServer().handle(initialize(requested))
                self.assertEqual((message["jsonrpc"], message["id"]), ("2.0", 1))
                result = message["result"]
                self.assertEqual(result["protocolVersion"], expected)
                self.assertIn("tools", result["capabilities"])
                self.assertEqual(result["serverInfo"]["version"], __version__)

    def test_ping_with_zero_id_gets_response(self):
        message = MCPCrossCheckServer().handle(request("ping", request_id=0))
        self.assertEqual(message, {"jsonrpc": "2.0", "id": 0, "result": {}})

    def test_tool_discovery(self):
        server = MCPCrossCheckServer()
        server.handle(initialize())
        response = server.handle(request("tools/list", request_id="tools"))
        self.assertEqual(response["id"], "tools")
        tools = {tool["name"]: tool for tool in response["result"]["tools"]}
        self.assertEqual(set(tools), {"audit_diff", "review_plan", "verify_invariants"})
        for name, required in (
            ("audit_diff", {"diff"}), ("review_plan", {"plan"}),
            ("verify_invariants", {"artifact", "invariants"}),
        ):
            with self.subTest(tool=name):
                schema = tools[name]["inputSchema"]
                self.assertEqual(schema["type"], "object")
                self.assertEqual(set(schema["required"]), required)
                self.assertEqual(schema["properties"]["context"]["type"], "string")

    def test_unknown_method(self):
        server = MCPCrossCheckServer()
        server.handle(initialize())
        response = server.handle(request("unknown", request_id="no-method"))
        self.assertEqual(response["id"], "no-method")
        self.assertEqual(response["error"]["code"], -32601)

    def test_march_batch_skips_notifications(self):
        server = MCPCrossCheckServer()
        server.handle(initialize(MARCH))
        silent = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        response = server.handle([
            request("ping", request_id=1), silent, request("ping", request_id="two"),
        ])
        self.assertEqual({reply["id"] for reply in response}, {1, "two"})
        self.assertTrue(all(reply["result"] == {} for reply in response))
        self.assertIsNone(server.handle([silent]))

    def test_november_rejects_batch(self):
        server = MCPCrossCheckServer()
        server.handle(initialize(NOVEMBER))
        response = server.handle([request("ping")])
        self.assertEqual(response["error"]["code"], -32600)


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.transport = Mock(return_value=json.dumps({
            "choices": [{"message": {"content": "PROCEED"}}],
        }).encode())
        config = ReviewerConfig(
            api_key="unit-test-key", model="independent-reviewer",
            base_url="https://reviewer.example/v1", timeout=12.5,
        )
        self.server = MCPCrossCheckServer(CrossCheckClient(config, self.transport))
        self.server.handle(initialize())

    def test_each_tool_forwards_prompt_and_payload_to_reviewer(self):
        for name, prompt, args in (
            ("audit_diff", AUDIT_DIFF_SYSTEM, {"diff": "-  old\n+  new\n", "context": "Ticket ñ"}),
            ("review_plan", REVIEW_PLAN_SYSTEM, {"plan": "Deploy in two stages"}),
            ("verify_invariants", VERIFY_INVARIANTS_SYSTEM, {
                "artifact": "value = 1", "invariants": ["value is positive", "value is an int"],
            }),
        ):
            with self.subTest(tool=name):
                self.transport.reset_mock()
                response = self.server.handle(call_tool(name, args))
                result = response["result"]
                self.assertFalse(result.get("isError", False))
                self.assertEqual(result["content"], [{"type": "text", "text": "PROCEED"}])
                self.transport.assert_called_once()
                outbound, timeout = self.transport.call_args.args
                self.assertEqual(timeout, 12.5)
                self.assertEqual(outbound.get_method(), "POST")
                self.assertEqual(outbound.full_url, "https://reviewer.example/v1/chat/completions")
                self.assertEqual(outbound.get_header("Authorization"), "Bearer unit-test-key")
                body = json.loads(outbound.data)
                self.assertEqual(body["model"], "independent-reviewer")
                system, user = body["messages"]
                self.assertEqual(system, {"role": "system", "content": prompt})
                self.assertEqual(user["role"], "user")
                self.assertEqual(json.loads(user["content"]), args)

    def test_invalid_arguments_never_reach_reviewer(self):
        for name, args in (
            ("audit_diff", {}), ("audit_diff", {"diff": " "}),
            ("review_plan", {"plan": 123}), ("verify_invariants", {"artifact": "x", "invariants": []}),
            ("verify_invariants", {"artifact": "x", "invariants": [""]}),
        ):
            with self.subTest(tool=name, arguments=args):
                response = self.server.handle(call_tool(name, args))
                self.assertTrue("error" in response or response["result"].get("isError"))
                self.transport.assert_not_called()

    def test_notification_cannot_trigger_reviewer(self):
        notification = call_tool("audit_diff", {"diff": "+x"})
        del notification["id"]
        self.assertIsNone(self.server.handle(notification))
        self.transport.assert_not_called()

    def test_missing_api_key_is_a_clean_tool_error(self):
        with patch.dict(os.environ, {}, clear=True):
            server = MCPCrossCheckServer(CrossCheckClient(transport=self.transport))
            server.handle(initialize())
            result = server.handle(call_tool("audit_diff", {"diff": "+x"}))["result"]
        self.assertIs(result["isError"], True)
        self.assertIn("CROSS_CHECK_API_KEY", result["content"][0]["text"])
        self.transport.assert_not_called()

    def test_malformed_reviewer_reply_is_a_clean_tool_error(self):
        for data in (b"not-json", b'{"choices": []}'):
            with self.subTest(reply=data):
                self.transport.return_value = data
                result = self.server.handle(call_tool("audit_diff", {"diff": "+x"}))["result"]
                self.assertIs(result["isError"], True)
                self.assertNotIn("unit-test-key", str(result))

    def test_upstream_http_errors_do_not_echo_the_response_or_credentials(self):
        private_detail = "provider-internal-detail"
        self.transport.side_effect = HTTPError(
            "https://reviewer.example/v1/chat/completions", 401, private_detail,
            {"X-Private": private_detail}, BytesIO(private_detail.encode()),
        )
        result = self.server.handle(call_tool("audit_diff", {"diff": "+x"}))["result"]
        self.assertIs(result["isError"], True)
        text = result["content"][0]["text"]
        self.assertIn("401", text)
        self.assertNotIn(private_detail, text)
        self.assertNotIn("unit-test-key", text)

    def test_invalid_configuration_prevents_outbound_requests(self):
        for overrides in (
            {"CROSS_CHECK_TIMEOUT": "invalid"}, {"CROSS_CHECK_TIMEOUT": "nan"},
            {"CROSS_CHECK_BASE_URL": "http://reviewer.example/v1"},
            {"CROSS_CHECK_BASE_URL": "https://me:private@reviewer.example/v1"},
        ):
            settings = {"CROSS_CHECK_API_KEY": "unit-test-key", **overrides}
            with self.subTest(overrides=overrides), patch.dict(os.environ, settings, clear=True):
                server = MCPCrossCheckServer(CrossCheckClient(transport=self.transport))
                server.handle(initialize())
                result = server.handle(call_tool("audit_diff", {"diff": "+x"}))["result"]
                self.assertIs(result["isError"], True)
                self.assertNotIn("private", result["content"][0]["text"])
                self.transport.assert_not_called()


class StdioAndCliTests(unittest.TestCase):
    def test_line_delimited_stdio_recovers_and_omits_notifications(self):
        frames = [
            json.dumps(initialize()),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            "{broken",
            json.dumps(request("ping", request_id="after-error")),
        ]
        completed = invoke_cli(stdin="\n".join(frames) + "\n")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        initialized, failure, ping = map(json.loads, completed.stdout.splitlines())
        self.assertEqual(initialized["result"]["protocolVersion"], MARCH)
        self.assertIsNone(failure["id"])
        self.assertEqual(failure["error"]["code"], -32700)
        self.assertEqual(ping, {"jsonrpc": "2.0", "id": "after-error", "result": {}})

    def test_version_needs_no_api_key(self):
        completed = invoke_cli("--version")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn(__version__, completed.stdout)

    def test_check_config_does_not_contact_provider_or_print_key(self):
        secret = "local-test-key-3323"
        result = invoke_cli("--check-config", config={
            "CROSS_CHECK_API_KEY": secret, "CROSS_CHECK_BASE_URL": "https://unused.invalid/v1",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(secret, result.stdout + result.stderr)
        missing = invoke_cli("--check-config")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("CROSS_CHECK_API_KEY", missing.stdout + missing.stderr)


if __name__ == "__main__":
    unittest.main()
