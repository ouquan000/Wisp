"""Wisp internal read-only MCP client for communicating with `bridges.houdini.mcp_server`.

Communicates over real MCP JSON-RPC 2.0 over stdio (`subprocess.Popen`), with:
- Automatic `initialize` + `notifications/initialized` handshake
- Strict timeout enforcement (safe on Windows pipes via reader thread)
- Context manager & clean shutdown guarantees
- Safe error dicts (`{"ok": False, "error": "..."}`) — never raises uncaught
  exceptions into the Wisp UI.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import subprocess
import sys
import threading
import weakref
from pathlib import Path
from typing import Any

from .hou_readonly_bridge import DEFAULT_MAX_NODES, DEFAULT_MAX_PANES, get_bridge_port
from .mcp_server import MCP_PROTOCOL_VERSION

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ACTIVE_CLIENTS: "weakref.WeakSet[HoudiniMcpClient]" = weakref.WeakSet()


def _cleanup_all_clients() -> None:
    for client in list(_ACTIVE_CLIENTS):
        try:
            client.close()
        except Exception:
            pass


atexit.register(_cleanup_all_clients)


class HoudiniMcpClient:
    """Read-only MCP JSON-RPC 2.0 stdio client for Wisp -> Houdini communication."""

    def __init__(
        self,
        port: int | None = None,
        timeout: float = 4.0,
        bridge_timeout: float = 2.5,
        python_executable: str | None = None,
        repo_root: str | Path | None = None,
    ) -> None:
        self.port = get_bridge_port(port)
        self.timeout = max(0.3, float(timeout))
        self.bridge_timeout = max(0.2, float(bridge_timeout))
        self.python_executable = python_executable or sys.executable
        self.repo_root = Path(repo_root) if repo_root is not None else _REPO_ROOT

        self._lock = threading.RLock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()
        self._next_id = 1
        self._initialized = False
        self._server_info: dict[str, Any] = {}
        self._last_stderr: list[str] = []

        _ACTIVE_CLIENTS.add(self)

    def __enter__(self) -> "HoudiniMcpClient":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Terminate the stdio MCP server subprocess and clean up resources."""
        with self._lock:
            proc = self._proc
            self._proc = None
            self._initialized = False
            self._fail_all_pending("MCP client closed")

        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass

    def _fail_all_pending(self, reason: str) -> None:
        with self._pending_lock:
            waiters = list(self._pending.values())
            self._pending.clear()
        for q in waiters:
            q.put({"_client_error": reason})

    def _stdout_reader(self, proc: subprocess.Popen[bytes]) -> None:
        stdout = proc.stdout
        if stdout is None:
            self._fail_all_pending("MCP server stdout missing")
            return
        try:
            while True:
                line = stdout.readline()
                if not line:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    msg = json.loads(stripped.decode("utf-8"))
                except Exception:
                    continue
                if not isinstance(msg, dict) or "id" not in msg:
                    continue
                req_id = msg.get("id")
                with self._pending_lock:
                    q = self._pending.pop(req_id, None) if isinstance(req_id, int) else None
                if q is not None:
                    q.put(msg)
        finally:
            self._fail_all_pending("MCP server process exited")

    def _stderr_drain(self, proc: subprocess.Popen[bytes]) -> None:
        stderr = proc.stderr
        if stderr is None:
            return
        try:
            while True:
                line = stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    self._last_stderr.append(text)
                    if len(self._last_stderr) > 20:
                        self._last_stderr.pop(0)
        except Exception:
            pass

    def _ensure_started(self) -> tuple[bool, str]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None and self._initialized:
                return True, ""

            if self._proc is not None and self._proc.poll() is not None:
                self.close()

            cmd = [
                self.python_executable,
                "-m",
                "bridges.houdini.mcp_server",
                "--port",
                str(self.port),
                "--timeout",
                str(self.bridge_timeout),
            ]
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"

            kwargs: dict[str, Any] = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "cwd": str(self.repo_root),
                "env": env,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

            try:
                proc = subprocess.Popen(cmd, **kwargs)
            except Exception as exc:
                return False, f"failed to spawn MCP server: {exc}"

            self._proc = proc
            self._initialized = False
            self._reader_thread = threading.Thread(
                target=self._stdout_reader,
                args=(proc,),
                name="WispHoudiniMcpReader",
                daemon=True,
            )
            self._reader_thread.start()
            self._stderr_thread = threading.Thread(
                target=self._stderr_drain,
                args=(proc,),
                name="WispHoudiniMcpStderr",
                daemon=True,
            )
            self._stderr_thread.start()

            init_resp = self._send_rpc_raw(
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "wisp-client", "version": "0.1.0"},
                },
            )
            if "_client_error" in init_resp:
                self.close()
                return False, str(init_resp["_client_error"])
            if "error" in init_resp:
                self.close()
                return False, f"MCP initialize error: {init_resp['error']}"

            result = init_resp.get("result") or {}
            self._server_info = result.get("serverInfo") or {}
            self._send_notification_raw("notifications/initialized", {})
            self._initialized = True
            return True, ""

    def _send_notification_raw(self, method: str, params: dict[str, Any] | None = None) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            proc.stdin.write(raw)
            proc.stdin.flush()
        except Exception:
            pass

    def _send_rpc_raw(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            proc = self._proc
            if proc is None or proc.stdin is None or proc.poll() is not None:
                return {"_client_error": "MCP server process is not running"}

            req_id = self._next_id
            self._next_id += 1
            resp_queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            with self._pending_lock:
                self._pending[req_id] = resp_queue

            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                payload["params"] = params
            raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            try:
                proc.stdin.write(raw)
                proc.stdin.flush()
            except Exception as exc:
                with self._pending_lock:
                    self._pending.pop(req_id, None)
                return {"_client_error": f"failed to write to MCP server: {exc}"}

        try:
            return resp_queue.get(timeout=self.timeout)
        except queue.Empty:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            return {"_client_error": f"MCP request '{method}' timed out after {self.timeout:.1f}s"}

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        ok, err = self._ensure_started()
        if not ok:
            return {"_client_error": err}
        resp = self._send_rpc_raw(method, params)
        if "_client_error" in resp:
            # Clean up dead/stuck subprocess so next call can recover cleanly.
            if self._proc is not None and self._proc.poll() is not None:
                self.close()
        return resp

    def ping(self) -> dict[str, Any]:
        """Send an MCP ping request."""
        try:
            resp = self._rpc("ping", {})
            if "_client_error" in resp:
                return {"ok": False, "error": str(resp["_client_error"])}
            if "error" in resp:
                return {"ok": False, "error": str(resp["error"].get("message", resp["error"]))}
            return {"ok": True, "serverInfo": dict(self._server_info)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def list_tools(self) -> dict[str, Any]:
        """Query MCP `tools/list`."""
        try:
            resp = self._rpc("tools/list", {})
            if "_client_error" in resp:
                return {"ok": False, "error": str(resp["_client_error"]), "tools": []}
            if "error" in resp:
                return {
                    "ok": False,
                    "error": str(resp["error"].get("message", resp["error"])),
                    "tools": [],
                }
            tools = (resp.get("result") or {}).get("tools") or []
            return {"ok": True, "tools": tools}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "tools": []}

    def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Invoke an MCP tool via `tools/call` and return its decoded payload dict."""
        try:
            resp = self._rpc(
                "tools/call",
                {"name": str(tool_name), "arguments": arguments or {}},
            )
            if "_client_error" in resp:
                return {"ok": False, "error": str(resp["_client_error"])}
            if "error" in resp:
                err_obj = resp["error"]
                if isinstance(err_obj, dict):
                    return {
                        "ok": False,
                        "error": str(err_obj.get("message", "MCP RPC error")),
                        "rpc_error_code": err_obj.get("code"),
                    }
                return {"ok": False, "error": str(err_obj)}

            result = resp.get("result")
            if not isinstance(result, dict):
                return {"ok": False, "error": "invalid MCP tool result"}

            structured = result.get("structuredContent")
            if isinstance(structured, dict):
                return structured

            # Fallback: parse first text content block
            content = result.get("content") or []
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "text":
                        text = item.get("text", "")
                        try:
                            parsed = json.loads(text)
                            if isinstance(parsed, dict):
                                return parsed
                        except Exception:
                            return {"ok": not bool(result.get("isError")), "text": text}
            return {"ok": not bool(result.get("isError")), "error": "empty MCP tool response"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def is_available(self) -> bool:
        """Return True iff the local Houdini read-only bridge responds healthy."""
        res = self.health()
        return bool(res.get("ok") and res.get("read_only", True))

    def health(self) -> dict[str, Any]:
        """Check Houdini bridge health via MCP `houdini_health` tool."""
        return self.call_tool("houdini_health", {})

    def heartbeat(self) -> dict[str, Any]:
        """Fetch lightweight Houdini scene revision / pwd / selection heartbeat."""
        return self.call_tool("houdini_heartbeat", {})

    def get_step_snapshot(
        self,
        focus_node_types: list[str] | None = None,
        focus_parms: list[str] | None = None,
        max_nodes: int = DEFAULT_MAX_NODES,
    ) -> dict[str, Any]:
        """Fetch sanitized Houdini step snapshot via MCP `houdini_get_step_snapshot`."""
        args: dict[str, Any] = {"max_nodes": int(max_nodes)}
        if focus_node_types is not None:
            args["focus_node_types"] = [str(x) for x in focus_node_types]
        if focus_parms is not None:
            args["focus_parms"] = [str(x) for x in focus_parms]
        return self.call_tool("houdini_get_step_snapshot", args)

    def get_parm_folder_state(
        self,
        parm_name: str,
        node_path: str = "",
        node_type: str = "",
    ) -> dict[str, Any]:
        """Fetch exact folder expansion state for a Houdini parameter via MCP."""
        args: dict[str, Any] = {"parm_name": str(parm_name)}
        if node_path:
            args["node_path"] = str(node_path)
        if node_type:
            args["node_type"] = str(node_type)
        return self.call_tool("houdini_get_parm_folder_state", args)

    def get_ui_anchors(
        self,
        max_panes: int = DEFAULT_MAX_PANES,
    ) -> dict[str, Any]:
        """Fetch Houdini UI pane/toolbar physical anchor rects via MCP `houdini_get_ui_anchors`."""
        return self.call_tool("houdini_get_ui_anchors", {"max_panes": int(max_panes)})
