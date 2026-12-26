"""Standard read-only MCP JSON-RPC 2.0 over stdio server for Houdini.

Run as:
    python -m bridges.houdini.mcp_server [--port 18765] [--timeout 3.0]

Protocol compatibility:
- Supports standard newline-delimited JSON-RPC 2.0 (MCP stdio transport)
  AND Content-Length framed JSON-RPC 2.0 transparently.
- Strictly exposes ONLY 5 read-only tools backed by the loopback Houdini
  read-only bridge at 127.0.0.1:<port>.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
from typing import Any, BinaryIO

from .hou_readonly_bridge import (
    DEFAULT_BRIDGE_HOST,
    DEFAULT_MAX_NODES,
    DEFAULT_MAX_PANES,
    get_bridge_port,
)

MCP_PROTOCOL_VERSION = "2025-03-26"
SERVER_NAME = "wisp-houdini-readonly-mcp"
SERVER_VERSION = "0.1.0"

_READONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "houdini_health",
        "description": (
            "Read-only health check for the local SideFX Houdini bridge. "
            "Returns Houdini version, UI availability, and read-only status."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": dict(_READONLY_ANNOTATIONS),
    },
    {
        "name": "houdini_heartbeat",
        "description": (
            "Ultra-lightweight read-only heartbeat returning scene_rev, active NetworkEditor pwd, "
            "selected node paths, and SceneViewer current state."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": dict(_READONLY_ANNOTATIONS),
    },
    {
        "name": "houdini_get_step_snapshot",
        "description": (
            "Read-only sanitized snapshot of the current Houdini network, selected nodes, "
            "flags, connections, key/non-default parameters, and parameter pane rectangle."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "focus_node_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional node type names to prioritize (e.g. ['polybevel', 'scatter']).",
                },
                "focus_parms": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional parameter names or labels to always include.",
                },
                "max_nodes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": DEFAULT_MAX_NODES,
                    "description": "Maximum number of nodes to return from the target network.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READONLY_ANNOTATIONS),
    },
    {
        "name": "houdini_get_parm_folder_state",
        "description": (
            "Read-only lookup of a Houdini parameter's containing folder chain and exact "
            "UI expansion state (Collapsible, Tabs, RadioButtons, Simple) plus parm pane rect."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "parm_name": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Parameter name, tuple name, or label (e.g. 'detectcollisions').",
                },
                "node_path": {
                    "type": "string",
                    "description": "Optional exact Houdini node path (e.g. '/obj/geo1/polybevel1').",
                },
                "node_type": {
                    "type": "string",
                    "description": "Optional node type or base type (e.g. 'polybevel' or 'polybevel::3.0').",
                },
            },
            "required": ["parm_name"],
            "additionalProperties": False,
        },
        "annotations": dict(_READONLY_ANNOTATIONS),
    },
    {
        "name": "houdini_get_ui_anchors",
        "description": (
            "Read-only lookup of Houdini desktop pane tabs, physical screen coordinates, "
            "DPI scale, and SceneViewer toolbar/stowbar anchor rectangles."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_panes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 128,
                    "default": DEFAULT_MAX_PANES,
                    "description": "Maximum number of desktop pane tabs to return.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READONLY_ANNOTATIONS),
    },
]

ALLOWED_TOOL_NAMES = frozenset(tool["name"] for tool in TOOLS)


class HoudiniBridgeHttpError(Exception):
    """Raised when the local Houdini bridge cannot be reached or returns invalid data."""


class HoudiniReadOnlyMcpServer:
    """Pure stdlib MCP JSON-RPC 2.0 server dispatching strictly to the local read-only bridge."""

    def __init__(self, port: int | None = None, timeout: float = 3.0) -> None:
        self.host = DEFAULT_BRIDGE_HOST
        self.port = get_bridge_port(port)
        self.timeout = max(0.2, float(timeout))

    def _call_bridge(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
            headers = {"Accept": "application/json"}
            payload_bytes: bytes | None = None
            if body is not None:
                payload_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json; charset=utf-8"
                headers["Content-Length"] = str(len(payload_bytes))
            conn.request(method, path, body=payload_bytes, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise HoudiniBridgeHttpError(
                    f"invalid JSON from Houdini bridge (HTTP {resp.status}): {exc}"
                ) from exc
            if not isinstance(parsed, dict):
                raise HoudiniBridgeHttpError(f"unexpected non-object response (HTTP {resp.status})")
            if resp.status >= 400 and "ok" not in parsed:
                parsed["ok"] = False
            return parsed
        except HoudiniBridgeHttpError:
            raise
        except Exception as exc:
            raise HoudiniBridgeHttpError(
                f"Houdini read-only bridge unreachable at {self.host}:{self.port}: {exc}"
            ) from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _execute_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "houdini_health":
            data = self._call_bridge("GET", "/health")
        elif name == "houdini_heartbeat":
            data = self._call_bridge("POST", "/heartbeat", {})
        elif name == "houdini_get_step_snapshot":
            payload: dict[str, Any] = {}
            if "focus_node_types" in arguments and arguments["focus_node_types"] is not None:
                payload["focus_node_types"] = list(arguments["focus_node_types"])
            if "focus_parms" in arguments and arguments["focus_parms"] is not None:
                payload["focus_parms"] = list(arguments["focus_parms"])
            if "max_nodes" in arguments and arguments["max_nodes"] is not None:
                payload["max_nodes"] = int(arguments["max_nodes"])
            data = self._call_bridge("POST", "/snapshot", payload)
        elif name == "houdini_get_parm_folder_state":
            parm_name = arguments.get("parm_name")
            if not isinstance(parm_name, str) or not parm_name.strip():
                data = {"ok": False, "error": "parm_name must be a non-empty string"}
            else:
                payload = {"parm_name": parm_name.strip()}
                if arguments.get("node_path"):
                    payload["node_path"] = str(arguments["node_path"]).strip()
                if arguments.get("node_type"):
                    payload["node_type"] = str(arguments["node_type"]).strip()
                data = self._call_bridge("POST", "/parm_folder_state", payload)
        elif name == "houdini_get_ui_anchors":
            payload = {}
            if "max_panes" in arguments and arguments["max_panes"] is not None:
                payload["max_panes"] = int(arguments["max_panes"])
            data = self._call_bridge("POST", "/ui_anchors", payload)
        else:
            raise ValueError(f"disallowed tool: {name}")

        return {
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
            "structuredContent": data,
            "isError": not bool(data.get("ok", False)),
        }

    def handle_message(self, message: Any) -> dict[str, Any] | None:
        """Process a single decoded JSON-RPC 2.0 message and return a response dict or None."""
        if not isinstance(message, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }

        has_id = "id" in message
        msg_id = message.get("id")
        method = message.get("method")
        params = message.get("params")

        if not isinstance(method, str) or not method:
            if not has_id:
                return None
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32600, "message": "Invalid Request: missing method"},
            }

        # Notifications (no id) never receive a response.
        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None
        if not has_id:
            return None

        if method == "initialize":
            client_proto = ""
            if isinstance(params, dict) and isinstance(params.get("protocolVersion"), str):
                client_proto = params["protocolVersion"].strip()
            protocol_version = client_proto or MCP_PROTOCOL_VERSION
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": protocol_version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": SERVER_VERSION,
                    },
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"tools": TOOLS},
            }

        if method == "tools/call":
            if not isinstance(params, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": "Invalid params: expected object"},
                }
            tool_name = params.get("name")
            arguments = params.get("arguments")
            if arguments is None:
                arguments = {}
            if not isinstance(tool_name, str) or tool_name not in ALLOWED_TOOL_NAMES:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {
                        "code": -32602,
                        "message": f"Unknown or disallowed tool: {tool_name!r}",
                    },
                }
            if not isinstance(arguments, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": "Invalid params: arguments must be an object"},
                }

            try:
                tool_result = self._execute_tool(tool_name, arguments)
            except HoudiniBridgeHttpError as exc:
                err_data = {"ok": False, "error": str(exc)}
                tool_result = {
                    "content": [{"type": "text", "text": json.dumps(err_data, ensure_ascii=False)}],
                    "structuredContent": err_data,
                    "isError": True,
                }
            except Exception as exc:
                err_data = {"ok": False, "error": f"tool execution failed: {exc}"}
                tool_result = {
                    "content": [{"type": "text", "text": json.dumps(err_data, ensure_ascii=False)}],
                    "structuredContent": err_data,
                    "isError": True,
                }

            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": tool_result,
            }

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def _read_framed_message(stream: BinaryIO) -> tuple[bytes | None, str]:
    """Read one JSON-RPC message supporting both newline-delimited JSON and Content-Length framing."""
    while True:
        line = stream.readline()
        if not line:
            return None, "newline"
        stripped = line.strip()
        if not stripped:
            continue

        lower_line = stripped.lower()
        if lower_line.startswith(b"content-length:"):
            try:
                content_length = int(stripped.split(b":", 1)[1].strip())
            except ValueError:
                return b"", "content-length"

            # Consume remaining header lines until empty line
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break

            if content_length <= 0:
                return b"", "content-length"
            body = stream.read(content_length)
            if not body:
                return None, "content-length"
            return body, "content-length"

        return stripped, "newline"


def _write_framed_message(stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "content-length":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def serve_stdio(
    server: HoudiniReadOnlyMcpServer,
    stdin_stream: BinaryIO | None = None,
    stdout_stream: BinaryIO | None = None,
) -> None:
    """Main stdio loop for the MCP JSON-RPC 2.0 server."""
    in_stream = stdin_stream if stdin_stream is not None else sys.stdin.buffer
    out_stream = stdout_stream if stdout_stream is not None else sys.stdout.buffer

    while True:
        raw_msg, framing = _read_framed_message(in_stream)
        if raw_msg is None:
            break

        try:
            decoded = json.loads(raw_msg.decode("utf-8"))
        except Exception as exc:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            _write_framed_message(out_stream, err_resp, framing)
            continue

        response = server.handle_message(decoded)
        if response is not None:
            _write_framed_message(out_stream, response, framing)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wisp Houdini read-only MCP stdio server")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Local Houdini read-only bridge port (defaults to WISP_HOUDINI_BRIDGE_PORT or 18765)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="HTTP timeout in seconds for talking to local Houdini bridge",
    )
    args = parser.parse_args(argv)

    env_timeout = os.environ.get("WISP_HOUDINI_BRIDGE_TIMEOUT", "").strip()
    timeout = args.timeout
    if timeout is None:
        try:
            timeout = float(env_timeout) if env_timeout else 3.0
        except ValueError:
            timeout = 3.0

    server = HoudiniReadOnlyMcpServer(port=args.port, timeout=timeout)
    serve_stdio(server)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
