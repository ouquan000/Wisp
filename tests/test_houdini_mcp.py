"""Unit & end-to-end tests for the Houdini read-only bridge and MCP stdio interface."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bridges.houdini.hou_readonly_bridge import (  # noqa: E402
    evaluate_folder_expansion,
    normalize_base_type,
    sanitize_value,
    start_readonly_bridge,
    stop_readonly_bridge,
)
from bridges.houdini.mcp_client import HoudiniMcpClient  # noqa: E402
from bridges.houdini.mcp_server import ALLOWED_TOOL_NAMES  # noqa: E402


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _find_hython() -> str | None:
    env_hython = os.environ.get("HYTHON_EXE", "").strip()
    if env_hython and Path(env_hython).is_file():
        return env_hython
    hfs = os.environ.get("HFS", "").strip()
    if hfs:
        cand = Path(hfs) / "bin" / ("hython.exe" if os.name == "nt" else "hython")
        if cand.is_file():
            return str(cand)
    found = shutil.which("hython")
    if found:
        return found
    prog_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Side Effects Software"
    if prog_files.is_dir():
        for p in sorted(prog_files.glob("Houdini*/bin/hython.exe"), reverse=True):
            if p.is_file():
                return str(p)
    return None


class TestSanitizationAndFolderRules(unittest.TestCase):
    def test_sanitize_disk_paths_and_preserve_houdini_node_paths(self) -> None:
        self.assertEqual(
            sanitize_value(r"C:\Users\alice\Documents\secret_project.hip"),
            "<LOCAL_PATH_REDACTED>",
        )
        self.assertEqual(
            sanitize_value(r"E:\Projects\client\cache\sim_001.bgeo.sc"),
            "<LOCAL_PATH_REDACTED>",
        )
        self.assertEqual(
            sanitize_value("/Users/alice/work/scene.hip"),
            "<LOCAL_PATH_REDACTED>",
        )
        self.assertEqual(
            sanitize_value("/home/bob/assets/tex.exr"),
            "<LOCAL_PATH_REDACTED>",
        )
        self.assertEqual(
            sanitize_value("Loaded file D:/secret/demo.hip ok"),
            "Loaded file <LOCAL_PATH_REDACTED> ok",
        )
        # Houdini internal node paths and versioned node types must stay intact.
        self.assertEqual(sanitize_value("/obj/test_geo/polybevel1"), "/obj/test_geo/polybevel1")
        self.assertEqual(sanitize_value("polybevel::3.0"), "polybevel::3.0")

    def test_sanitize_long_vex_text(self) -> None:
        vex = "vector pos = @P;\nfloat amp = chf('amp');\n" + ("pos.y += sin(pos.x * 3.14159);\n" * 6)
        self.assertGreater(len(vex), 120)
        self.assertEqual(sanitize_value(vex), f"<TEXT_LEN:{len(vex)}>")

    def test_sanitize_primitives_and_containers(self) -> None:
        self.assertIsNone(sanitize_value(None))
        self.assertIs(sanitize_value(True), True)
        self.assertEqual(sanitize_value(42), 42)
        self.assertEqual(sanitize_value(0.08), 0.08)
        self.assertIsNone(sanitize_value(float("nan")))
        self.assertEqual(
            sanitize_value([r"C:\secret\a.hip", "/obj/geo1/box1", 12]),
            ["<LOCAL_PATH_REDACTED>", "/obj/geo1/box1", 12],
        )

    def test_normalize_base_type(self) -> None:
        self.assertEqual(normalize_base_type("polybevel::3.0"), "polybevel")
        self.assertEqual(normalize_base_type("Scatter::2.0"), "scatter")
        self.assertEqual(normalize_base_type("box"), "box")

    def test_folder_expansion_rules(self) -> None:
        # Collapsible: 0 -> False, 1 -> True
        self.assertFalse(evaluate_folder_expansion("Collapsible", (0,), 0))
        self.assertTrue(evaluate_folder_expansion("Collapsible", (1,), 0))
        # Tabs & RadioButtons: eval()[0] == idx
        self.assertTrue(evaluate_folder_expansion("Tabs", (0,), 0))
        self.assertFalse(evaluate_folder_expansion("Tabs", (0,), 1))
        self.assertTrue(evaluate_folder_expansion("Tabs", (1,), 1))
        self.assertTrue(evaluate_folder_expansion("RadioButtons", (2,), 2))
        self.assertFalse(evaluate_folder_expansion("RadioButtons", (0,), 2))
        # Simple: always expanded even when eval is (0,)
        self.assertTrue(evaluate_folder_expansion("Simple", (0,), 0))


class TestBridgeSecurityAndMcpWithMockBridge(unittest.TestCase):
    def setUp(self) -> None:
        stop_readonly_bridge()

        def fake_health() -> dict[str, Any]:
            return {
                "ok": True,
                "software": "houdini",
                "version": "22.0.368",
                "ui_available": True,
                "read_only": True,
            }

        def fake_snapshot(
            focus_node_types: list[str] | None,
            focus_parms: list[str] | None,
            max_nodes: int,
        ) -> dict[str, Any]:
            return {
                "ok": True,
                "timestamp": 1700000000.0,
                "software": "houdini",
                "version": "22.0.368",
                "network_path": "/obj/geo1",
                "network_category": "Sop",
                "selected_nodes": [
                    {
                        "name": "polybevel1",
                        "path": "/obj/geo1/polybevel1",
                        "type": "polybevel::3.0",
                        "base_type": "polybevel",
                    }
                ],
                "nodes": [
                    {
                        "name": "box1",
                        "path": "/obj/geo1/box1",
                        "type": "box",
                        "base_type": "box",
                        "display_flag": False,
                        "render_flag": False,
                        "bypass": False,
                        "warnings": [],
                        "errors": [],
                        "inputs": [],
                        "parms": {},
                    },
                    {
                        "name": "polybevel1",
                        "path": "/obj/geo1/polybevel1",
                        "type": "polybevel::3.0",
                        "base_type": "polybevel",
                        "display_flag": True,
                        "render_flag": True,
                        "bypass": False,
                        "warnings": [],
                        "errors": [],
                        "inputs": [
                            {
                                "input_index": 0,
                                "from_name": "box1",
                                "from_type": "box",
                                "from_output": 0,
                            }
                        ],
                        "parms": {
                            "offset": {
                                "value": 0.08,
                                "label": "Distance",
                                "is_default": False,
                                "folders": [
                                    {
                                        "name": "Offsetting",
                                        "type": "Simple",
                                        "index": 0,
                                        "expanded": True,
                                    }
                                ],
                                "all_folders_expanded": True,
                            }
                        },
                    },
                ],
                "connections": [
                    {
                        "from_name": "box1",
                        "from_type": "box",
                        "from_output": 0,
                        "to_name": "polybevel1",
                        "to_type": "polybevel::3.0",
                        "to_input": 0,
                    }
                ],
                "parm_pane_rect": [1743, 186, 2559, 806],
                "warnings": [],
                "errors": [],
                "_echo": {
                    "focus_node_types": focus_node_types,
                    "focus_parms": focus_parms,
                    "max_nodes": max_nodes,
                },
            }

        def fake_parm_state(parm_name: str, node_path: str, node_type: str) -> dict[str, Any]:
            return {
                "ok": True,
                "node_path": node_path or "/obj/geo1/polybevel1",
                "node_type": node_type or "polybevel::3.0",
                "parm_name": parm_name,
                "parm_label": "Detect Collisions",
                "value": 1,
                "is_visible_rule": True,
                "folders": [
                    {"name": "Offsetting", "type": "Simple", "index": 0, "expanded": True},
                    {
                        "name": "Collisions and Limits",
                        "type": "Collapsible",
                        "index": 0,
                        "expanded": False,
                    },
                ],
                "all_folders_expanded": False,
                "first_collapsed_folder": "Collisions and Limits",
                "parm_pane_rect": [1743, 186, 2559, 806],
            }

        def fake_ui_anchors(max_panes: int) -> dict[str, Any]:
            return {
                "ok": True,
                "software": "houdini",
                "version": "22.0.368",
                "ui_available": True,
                "desktop_name": "Build",
                "dpi_scale": 1.25,
                "main_window_rect_physical": [0, 0, 2560, 1440],
                "panes": [
                    {
                        "name": "panetab1",
                        "type": "SceneViewer",
                        "is_current": True,
                        "pwd": "/obj",
                        "rect_logical": [0, 100, 1100, 1000],
                        "rect_physical": [0, 125, 1375, 1250],
                    }
                ][:max_panes],
                "scene_viewer": {
                    "present": True,
                    "current_state": "objview",
                    "viewport_type": "Perspective",
                    "show_selection_bar": True,
                    "show_display_bar": True,
                    "show_operation_bar": True,
                    "show_stowbars": True,
                    "pane_rect_physical": [0, 125, 1375, 1250],
                    "left_toolbar_rect_physical": [0, 185, 58, 1250],
                    "right_display_bar_rect_physical": [1317, 185, 1375, 1250],
                    "left_stow_rect_physical": [0, 185, 20, 1250],
                    "right_stow_rect_physical": [1355, 185, 1375, 1250],
                },
            }

        def fake_heartbeat() -> dict[str, Any]:
            return {
                "ok": True,
                "timestamp": 1700000001.0,
                "scene_rev": 7,
                "pwd": "/obj/geo1",
                "selected_paths": ["/obj/geo1/polybevel1"],
                "viewer_state": "objview",
            }

        info = start_readonly_bridge(
            host="127.0.0.1",
            port=0,
            _health_fn=fake_health,
            _heartbeat_fn=fake_heartbeat,
            _snapshot_fn=fake_snapshot,
            _parm_state_fn=fake_parm_state,
            _ui_anchors_fn=fake_ui_anchors,
        )
        self.port = int(info["port"])

    def tearDown(self) -> None:
        stop_readonly_bridge()

    def test_bridge_rejects_non_loopback_host(self) -> None:
        stop_readonly_bridge()
        with self.assertRaises(ValueError):
            start_readonly_bridge(host="0.0.0.0", port=0)

    def test_bridge_enforces_http_whitelist_and_readonly_methods(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2.0)
        try:
            # Forbidden arbitrary execution endpoint
            conn.request("POST", "/exec", body=b'{"code":"import os"}', headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 403)
            self.assertFalse(body["ok"])
            conn.close()

            # Disallowed HTTP method on whitelisted path
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2.0)
            conn.request("DELETE", "/health")
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 405)
            self.assertFalse(body["ok"])
            conn.close()

            # Disallowed extra parameter on /snapshot
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2.0)
            conn.request(
                "POST",
                "/snapshot",
                body=b'{"code": "hou.hipFile.clear()"}',
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 400)
            self.assertFalse(body["ok"])
        finally:
            conn.close()

    def test_full_mcp_stdio_flow_and_tool_whitelist(self) -> None:
        with HoudiniMcpClient(port=self.port, timeout=5.0) as client:
            ping_res = client.ping()
            self.assertTrue(ping_res["ok"])

            tools_res = client.list_tools()
            self.assertTrue(tools_res["ok"])
            tools = tools_res["tools"]
            tool_names = {t["name"] for t in tools}
            self.assertEqual(
                tool_names,
                {
                    "houdini_health",
                    "houdini_heartbeat",
                    "houdini_get_step_snapshot",
                    "houdini_get_parm_folder_state",
                    "houdini_get_ui_anchors",
                },
            )
            self.assertEqual(tool_names, ALLOWED_TOOL_NAMES)
            for tool in tools:
                self.assertIn("inputSchema", tool)
                ann = tool.get("annotations") or {}
                self.assertTrue(ann.get("readOnlyHint"))
                self.assertFalse(ann.get("destructiveHint"))
                self.assertTrue(ann.get("idempotentHint"))
                self.assertFalse(ann.get("openWorldHint"))

            # Unknown / write tool must be rejected cleanly
            bad_res = client.call_tool("houdini_run_python", {"code": "1+1"})
            self.assertFalse(bad_res["ok"])
            self.assertEqual(bad_res.get("rpc_error_code"), -32602)

            # High-level health & heartbeat
            self.assertTrue(client.is_available())
            health = client.health()
            self.assertTrue(health["ok"])
            self.assertEqual(health["software"], "houdini")
            self.assertTrue(health["read_only"])

            hb = client.heartbeat()
            self.assertTrue(hb["ok"])
            self.assertEqual(hb["scene_rev"], 7)
            self.assertEqual(hb["pwd"], "/obj/geo1")

            # High-level snapshot
            snap = client.get_step_snapshot(
                focus_node_types=["polybevel"],
                focus_parms=["offset"],
                max_nodes=50,
            )
            self.assertTrue(snap["ok"])
            self.assertEqual(snap["network_path"], "/obj/geo1")
            self.assertEqual(snap["parm_pane_rect"], [1743, 186, 2559, 806])
            self.assertEqual(snap["connections"][0]["to_name"], "polybevel1")

            # High-level parm folder state
            pstate = client.get_parm_folder_state("detectcollisions", node_type="polybevel")
            self.assertTrue(pstate["ok"])
            self.assertFalse(pstate["all_folders_expanded"])
            self.assertEqual(pstate["first_collapsed_folder"], "Collisions and Limits")
            self.assertTrue(pstate["is_visible_rule"])

    def test_mcp_server_supports_content_length_framing(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, "-m", "bridges.houdini.mcp_server", "--port", str(self.port)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(REPO_ROOT),
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}).encode("utf-8")
            frame = f"Content-Length: {len(req)}\r\n\r\n".encode("ascii") + req
            proc.stdin.write(frame)
            proc.stdin.flush()

            header = proc.stdout.readline().decode("ascii").strip()
            self.assertTrue(header.lower().startswith("content-length:"))
            length = int(header.split(":", 1)[1].strip())
            blank = proc.stdout.readline()
            self.assertIn(blank, (b"\r\n", b"\n"))
            body = json.loads(proc.stdout.read(length).decode("utf-8"))
            self.assertEqual(body["id"], 1)
            self.assertEqual(body["result"], {})
        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=3.0)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()


class TestOfflineGracefulDegradation(unittest.TestCase):
    def test_offline_bridge_returns_safe_error_dicts_without_raising(self) -> None:
        unused_port = _find_free_port()
        with HoudiniMcpClient(port=unused_port, timeout=4.0, bridge_timeout=0.5) as client:
            self.assertFalse(client.is_available())

            health = client.health()
            self.assertFalse(health["ok"])
            self.assertIn("error", health)

            snap = client.get_step_snapshot()
            self.assertFalse(snap["ok"])
            self.assertIn("error", snap)

            pstate = client.get_parm_folder_state("offset")
            self.assertFalse(pstate["ok"])
            self.assertIn("error", pstate)


class TestRealHythonEndToEnd(unittest.TestCase):
    def test_real_hython_blank_scene_e2e(self) -> None:
        hython_exe = _find_hython()
        if not hython_exe:
            self.skipTest("hython executable not found on this machine")

        driver_code = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "import hou\n"
            "from bridges.houdini.hou_readonly_bridge import start_readonly_bridge, stop_readonly_bridge\n"
            "geo = hou.node('/obj').createNode('geo', 'test_geo')\n"
            "box = geo.createNode('box', 'box1')\n"
            "bevel = geo.createNode('polybevel::3.0', 'polybevel1')\n"
            "bevel.setInput(0, box)\n"
            "bevel.parm('offset').set(0.08)\n"
            "bevel.parm('divisions').set(2)\n"
            "bevel.setDisplayFlag(True)\n"
            "bevel.setRenderFlag(True)\n"
            "scatter = geo.createNode('scatter::2.0', 'scatter1')\n"
            "scatter.setInput(0, bevel)\n"
            "wrangle = geo.createNode('attribwrangle', 'wrangle1')\n"
            "wrangle.setInput(0, scatter)\n"
            "wrangle.parm('snippet').set('vector pos = @P;\\n' + ('pos.y += sin(pos.x * 3.14159);\\n' * 6))\n"
            "file_sop = geo.createNode('file', 'file1')\n"
            "file_sop.parm('file').set(r'C:\\Users\\alice\\secret\\mesh.bgeo.sc')\n"
            "bevel.setSelected(True, clear_all_selected=True)\n"
            "info = start_readonly_bridge(host='127.0.0.1', port=0)\n"
            "print('BRIDGE_READY ' + str(info['port']), flush=True)\n"
            "try:\n"
            "    sys.stdin.readline()\n"
            "finally:\n"
            "    stop_readonly_bridge()\n"
        )

        proc = subprocess.Popen(
            [hython_exe, "-c", driver_code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(REPO_ROOT),
        )
        try:
            assert proc.stdout is not None and proc.stdin is not None
            bridge_port = None
            for _ in range(30):
                line = proc.stdout.readline().decode("utf-8", errors="replace").strip()
                if line.startswith("BRIDGE_READY "):
                    bridge_port = int(line.split(" ", 1)[1])
                    break
                if proc.poll() is not None:
                    err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                    self.fail(f"hython exited early (code={proc.returncode}): {err}")
            self.assertIsNotNone(bridge_port, "Did not receive BRIDGE_READY port from hython")
            assert bridge_port is not None

            with HoudiniMcpClient(port=bridge_port, timeout=6.0, bridge_timeout=4.0) as client:
                # 1. Health
                health = client.health()
                self.assertTrue(health["ok"])
                self.assertEqual(health["software"], "houdini")
                self.assertTrue(health["read_only"])
                self.assertFalse(health["ui_available"])
                self.assertTrue(str(health["version"]).startswith("22."))
                # Ensure no disk path or hip path is leaked
                self.assertNotIn("hip", json.dumps(health).lower())

                # 2. Step snapshot
                snap = client.get_step_snapshot(
                    focus_node_types=["polybevel", "scatter"],
                    focus_parms=["offset", "detectcollisions"],
                    max_nodes=80,
                )
                self.assertTrue(snap["ok"])
                self.assertEqual(snap["network_path"], "/obj/test_geo")
                self.assertEqual(snap["network_category"], "Sop")
                self.assertIsNone(snap["parm_pane_rect"])

                sel_names = [s["name"] for s in snap["selected_nodes"]]
                self.assertEqual(sel_names, ["polybevel1"])
                self.assertEqual(snap["selected_nodes"][0]["base_type"], "polybevel")

                nodes_by_name = {n["name"]: n for n in snap["nodes"]}
                self.assertIn("box1", nodes_by_name)
                self.assertIn("polybevel1", nodes_by_name)
                self.assertIn("scatter1", nodes_by_name)

                bevel_node = nodes_by_name["polybevel1"]
                self.assertEqual(bevel_node["base_type"], "polybevel")
                self.assertTrue(bevel_node["display_flag"])
                self.assertTrue(bevel_node["render_flag"])
                self.assertFalse(bevel_node["bypass"])
                self.assertAlmostEqual(bevel_node["parms"]["offset"]["value"], 0.08, places=4)
                self.assertFalse(bevel_node["parms"]["offset"]["is_default"])
                self.assertIn("detectcollisions", bevel_node["parms"])
                self.assertFalse(bevel_node["parms"]["detectcollisions"]["all_folders_expanded"])

                conn_pairs = {(c["from_name"], c["to_name"], c["to_input"]) for c in snap["connections"]}
                self.assertIn(("box1", "polybevel1", 0), conn_pairs)
                self.assertIn(("polybevel1", "scatter1", 0), conn_pairs)

                # Verify real VEX code and disk path redaction in snapshot
                wrangle_node = nodes_by_name["wrangle1"]
                self.assertTrue(
                    str(wrangle_node["parms"]["snippet"]["value"]).startswith("<TEXT_LEN:")
                )
                file_node = nodes_by_name["file1"]
                self.assertEqual(
                    file_node["parms"]["file"]["value"],
                    "<LOCAL_PATH_REDACTED>",
                )
                self.assertNotIn("alice", json.dumps(snap))

                # 3. Collapsible folder state: detectcollisions (Simple=True, Collapsible=False)
                st_dc = client.get_parm_folder_state("detectcollisions", node_type="polybevel")
                self.assertTrue(st_dc["ok"])
                self.assertEqual(st_dc["node_path"], "/obj/test_geo/polybevel1")
                self.assertEqual(st_dc["parm_name"], "detectcollisions")
                self.assertTrue(st_dc["is_visible_rule"])
                self.assertFalse(st_dc["all_folders_expanded"])
                self.assertEqual(st_dc["first_collapsed_folder"], "Collisions and Limits")
                self.assertEqual(len(st_dc["folders"]), 2)
                self.assertEqual(st_dc["folders"][0]["type"], "Simple")
                self.assertTrue(st_dc["folders"][0]["expanded"])
                self.assertEqual(st_dc["folders"][1]["type"], "Collapsible")
                self.assertFalse(st_dc["folders"][1]["expanded"])

                # 4. Simple folder only: offset must report all_folders_expanded=True
                st_off = client.get_parm_folder_state("offset", node_type="polybevel")
                self.assertTrue(st_off["ok"])
                self.assertTrue(st_off["all_folders_expanded"])
                self.assertEqual(st_off["first_collapsed_folder"], "")

                # 5. Tabs folder state on scatter: npts (tab 0 active -> True) vs useprimnumattrib (tab 1 -> False)
                st_npts = client.get_parm_folder_state("npts", node_type="scatter")
                self.assertTrue(st_npts["ok"])
                self.assertTrue(st_npts["all_folders_expanded"])
                self.assertEqual(st_npts["folders"][0]["type"], "Tabs")
                self.assertTrue(st_npts["folders"][0]["expanded"])

                st_prim = client.get_parm_folder_state("useprimnumattrib", node_type="scatter")
                self.assertTrue(st_prim["ok"])
                self.assertFalse(st_prim["all_folders_expanded"])
                self.assertEqual(st_prim["first_collapsed_folder"], "Output Attributes")
                self.assertEqual(st_prim["folders"][0]["type"], "Tabs")
                self.assertEqual(st_prim["folders"][0]["index"], 1)
                self.assertFalse(st_prim["folders"][0]["expanded"])
        finally:
            try:
                if proc.stdin:
                    proc.stdin.write(b"quit\n")
                    proc.stdin.flush()
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=5.0)
            except Exception:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    proc.kill()
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
