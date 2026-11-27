"""Line-delimited JSON-RPC over MCP's stdio transport."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from typing import BinaryIO, TextIO

from . import __version__
from .client import CrossCheckClient, ReviewerConfig, ReviewerError
from .prompts import AUDIT_DIFF_SYSTEM, REVIEW_PLAN_SYSTEM, VERIFY_INVARIANTS_SYSTEM

VERSIONS = ("2025-03-26", "2024-11-05")
MAX_LINE = 16 * 1024 * 1024


@dataclass(frozen=True)
class Tool:
    description: str
    system: str
    field: str
    field_description: str
    needs_invariants: bool = False

    def schema(self) -> dict:
        nonblank = {"type": "string", "pattern": r"\S"}
        properties = {
            self.field: {**nonblank, "description": self.field_description},
            "context": {"type": "string", "description": "Optional goals or constraints."},
        }
        required = [self.field]
        if self.needs_invariants:
            properties["invariants"] = {
                "type": "array",
                "minItems": 1,
                "items": nonblank,
                "description": "Conditions the artifact must preserve.",
            }
            required.append("invariants")
        return {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        }

    def validate(self, arguments: dict) -> None:
        allowed = {self.field, "context"}
        value = arguments.get(self.field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{self.field} must be a nonblank string")
        if "context" in arguments and not isinstance(arguments["context"], str):
            raise ValueError("context must be a string")
        if self.needs_invariants:
            allowed.add("invariants")
            rules = arguments.get("invariants")
            if not isinstance(rules, list) or not rules or not all(
                isinstance(rule, str) and rule.strip() for rule in rules
            ):
                raise ValueError("invariants must be a nonempty array of nonblank strings")
        if arguments.keys() - allowed:
            raise ValueError("Unexpected tool argument")


TOOLS = {
    "audit_diff": Tool(
        "Review a proposed git diff for regressions and missing checks.", AUDIT_DIFF_SYSTEM,
        "diff", "The unified diff to review.",
    ),
    "review_plan": Tool(
        "Review an implementation plan's assumptions and failure modes.", REVIEW_PLAN_SYSTEM,
        "plan", "The implementation plan to review.",
    ),
    "verify_invariants": Tool(
        "Check whether a supplied artifact preserves each stated invariant.",
        VERIFY_INVARIANTS_SYSTEM, "artifact", "The code, diff, or design to check.", True,
    ),
}


def _error(request_id: int | str | None, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _invalid_constant(token: str) -> None:
    raise ValueError(f"Invalid JSON constant: {token}")


class MCPCrossCheckServer:
    def __init__(self, client: CrossCheckClient | None = None):
        self.client = CrossCheckClient() if client is None else client
        self.version: str | None = None

    def handle(self, message: object) -> dict | list | None:
        """Dispatch a decoded message. Notifications produce no output."""
        if isinstance(message, list):
            if not message or self.version != VERSIONS[0]:
                return _error(None, -32600, "Invalid or unsupported batch")
            replies = (self._request(item, in_batch=True) for item in message)
            return [reply for reply in replies if reply is not None] or None
        return self._request(message)

    def _request(self, message: object, *, in_batch: bool = False) -> dict | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, -32600, "Invalid request")
        method = message.get("method")
        if not isinstance(method, str):
            # This server never issues its own requests. Discard incoming responses.
            if "id" in message and ("result" in message or "error" in message):
                return None
            return _error(None, -32600, "Invalid request")
        if "id" not in message:
            return None
        request_id = message["id"]
        if type(request_id) not in (int, str):
            return _error(None, -32600, "Expected a string or integer request ID")
        params = message.get("params", {})
        if not isinstance(params, dict):
            return _error(request_id, -32602, "Expected an object for params")

        if method == "ping":
            result = {}
        elif method == "initialize":
            if in_batch or self.version is not None:
                return _error(request_id, -32600, "Initialize once in a standalone request")
            requested = params.get("protocolVersion")
            info = params.get("clientInfo")
            if (
                not isinstance(requested, str)
                or not isinstance(params.get("capabilities"), dict)
                or not isinstance(info, dict)
                or not all(isinstance(info.get(key), str) for key in ("name", "version"))
            ):
                return _error(request_id, -32602, "Expected protocolVersion, capabilities and clientInfo")
            self.version = requested if requested in VERSIONS else VERSIONS[0]
            result = {
                "protocolVersion": self.version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mcp-cross-check", "version": __version__},
            }
        elif self.version is None:
            return _error(request_id, -32002, "Initialize the MCP session first")
        elif method == "tools/list":
            if "cursor" in params:
                return _error(request_id, -32602, "Invalid cursor")
            result = {
                "tools": [
                    {"name": name, "description": tool.description, "inputSchema": tool.schema()}
                    for name, tool in TOOLS.items()
                ]
            }
        elif method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments", {})
            if not isinstance(name, str) or name not in TOOLS:
                return _error(request_id, -32602, "Unknown tool")
            if not isinstance(arguments, dict):
                return _error(request_id, -32602, "Expected an object for arguments")
            tool = TOOLS[name]
            try:
                tool.validate(arguments)
            except ValueError as exc:
                return _error(request_id, -32602, str(exc))
            try:
                text = self.client.review(tool.system, arguments)
                failed = False
            except ReviewerError as exc:
                text, failed = str(exc), True
            result = {"content": [{"type": "text", "text": text}], "isError": failed}
        else:
            return _error(request_id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def serve(self, input_stream: BinaryIO | TextIO, output_stream: TextIO) -> None:
        """Read one UTF-8 message per line, flushing each response immediately."""
        while line := input_stream.readline(MAX_LINE + 1):
            if len(line) > MAX_LINE:
                while line and not line.endswith(b"\n" if isinstance(line, bytes) else "\n"):
                    line = input_stream.readline(MAX_LINE + 1)
                response = _error(None, -32600, "Message exceeds the 16 MiB frame limit")
            else:
                try:
                    frame = line.decode("utf-8") if isinstance(line, bytes) else line
                    message = json.loads(frame, parse_constant=_invalid_constant)
                except (ValueError, RecursionError):
                    response = _error(None, -32700, "Parse error")
                else:
                    response = self.handle(message)
            if response is not None:
                print(json.dumps(response, separators=(",", ":")), file=output_stream, flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--check-config", action="store_true", help="validate reviewer settings offline")
    args = parser.parse_args(argv)
    if args.check_config:
        try:
            ReviewerConfig.from_env().validate()
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print("Reviewer configuration is valid.")
        return 0
    try:
        MCPCrossCheckServer().serve(sys.stdin.buffer, sys.stdout)
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
