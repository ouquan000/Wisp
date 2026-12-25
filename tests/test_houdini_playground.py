"""Unit & integration tests for Houdini one-click practice playground & 123.py autoload."""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bridges.houdini import (  # noqa: E402
    build_houdini_launch_env,
    find_houdini_executable,
    get_houdini_playground_status,
    launch_houdini_playground,
)
from bridges.houdini import playground  # noqa: E402


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _derive_hython_from_gui_exe(gui_exe: Path | None) -> Path | None:
    if gui_exe is None:
        return None
    name = "hython.exe" if os.name == "nt" else "hython"
    cand = gui_exe.parent / name
    return cand if cand.is_file() else None


class TestBuildHoudiniLaunchEnv(unittest.TestCase):
    def test_preserves_existing_env_and_appends_default_ampersand_when_no_houdini_path(self) -> None:
        before_os_env = dict(os.environ)
        base = {
            "PATH": r"C:\Windows\System32",
            "CUSTOM_VAR": "keep-me",
        }
        env = build_houdini_launch_env(base_env=base, port=19876, repo_root=REPO_ROOT)

        sep = ";" if os.name == "nt" else ":"
        expected_autoload = str((REPO_ROOT / "bridges" / "houdini" / "autoload").resolve())

        self.assertEqual(env["CUSTOM_VAR"], "keep-me")
        self.assertEqual(env["PATH"], r"C:\Windows\System32")
        self.assertEqual(env["HOUDINI_PATH"], f"{expected_autoload}{sep}&")
        self.assertEqual(env["WISP_REPO_ROOT"], str(REPO_ROOT.resolve()))
        self.assertEqual(env["WISP_HOUDINI_BRIDGE_PORT"], "19876")

        # Must never mutate input mapping or global os.environ
        self.assertNotIn("HOUDINI_PATH", base)
        self.assertNotIn("WISP_REPO_ROOT", base)
        self.assertEqual(dict(os.environ), before_os_env)

    def test_prepends_autoload_while_preserving_existing_houdini_path(self) -> None:
        sep = ";" if os.name == "nt" else ":"
        existing = f"/studio/otls{sep}&"
        base = {
            "HOUDINI_PATH": existing,
            "KEEP_FLAG": "1",
        }
        env = build_houdini_launch_env(base_env=base, port=18765, repo_root=REPO_ROOT)

        expected_autoload = str((REPO_ROOT / "bridges" / "houdini" / "autoload").resolve())
        self.assertEqual(env["HOUDINI_PATH"], f"{expected_autoload}{sep}{existing}")
        self.assertEqual(env["KEEP_FLAG"], "1")
        self.assertEqual(base["HOUDINI_PATH"], existing)

        # Idempotent if autoload dir is already present
        env_again = build_houdini_launch_env(base_env=env, port=18765, repo_root=REPO_ROOT)
        self.assertEqual(env_again["HOUDINI_PATH"], env["HOUDINI_PATH"])


class TestFindHoudiniExecutable(unittest.TestCase):
    def test_respects_wisp_houdini_exe_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / ("houdini.exe" if os.name == "nt" else "houdini")
            fake_exe.write_bytes(b"")
            with mock.patch.dict(os.environ, {"WISP_HOUDINI_EXE": str(fake_exe)}, clear=False):
                found = find_houdini_executable()
                self.assertEqual(found, fake_exe)

    def test_respects_hfs_env_when_no_explicit_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir(parents=True)
            fake_exe = bin_dir / ("houdinifx.exe" if os.name == "nt" else "houdinifx")
            fake_exe.write_bytes(b"")
            with mock.patch.dict(
                os.environ,
                {"WISP_HOUDINI_EXE": "", "HFS": tmp},
                clear=False,
            ):
                found = find_houdini_executable()
                self.assertEqual(found, fake_exe)


class TestPlaygroundStateMachineAndAntiDuplicate(unittest.TestCase):
    def setUp(self) -> None:
        playground._reset_managed_state()

    def tearDown(self) -> None:
        playground._reset_managed_state()

    def test_idle_to_starting_to_duplicate_click_block_to_connected(self) -> None:
        fake_exe = Path("houdinifx.exe")
        running_pids: list[int] = []
        health_response: dict[str, object] | None = None

        def fake_popen(cmd, **kwargs):  # type: ignore[no-untyped-def]
            # Verify blank launch (no .hip argument) and injected env
            self.assertEqual(cmd, [str(fake_exe)])
            self.assertIn("env", kwargs)
            self.assertIn("HOUDINI_PATH", kwargs["env"])
            self.assertEqual(kwargs["env"]["WISP_HOUDINI_BRIDGE_PORT"], "19111")
            running_pids.append(4242)
            return SimpleNamespace(pid=4242)

        with (
            mock.patch.object(playground, "find_houdini_executable", return_value=fake_exe),
            mock.patch.object(playground, "_list_running_houdini_pids", side_effect=lambda: list(running_pids)),
            mock.patch.object(playground, "_probe_bridge_health", side_effect=lambda _p: health_response),
            mock.patch.object(playground.subprocess, "Popen", side_effect=fake_popen) as popen_mock,
        ):
            # 1. Idle state
            st_idle = get_houdini_playground_status(port=19111)
            self.assertEqual(st_idle["status"], "idle")
            self.assertTrue(st_idle["can_launch"])
            self.assertTrue(st_idle["houdini_found"])
            self.assertFalse(st_idle["bridge_connected"])
            self.assertEqual(st_idle["existing_processes"], 0)

            # 2. First launch succeeds -> starting
            res1 = launch_houdini_playground(port=19111)
            self.assertTrue(res1["ok"])
            self.assertTrue(res1["launched"])
            self.assertEqual(res1["status"], "starting")
            self.assertEqual(res1["pid"], 4242)
            self.assertEqual(popen_mock.call_count, 1)

            st_starting = get_houdini_playground_status(port=19111)
            self.assertEqual(st_starting["status"], "starting")
            self.assertFalse(st_starting["can_launch"])
            self.assertEqual(st_starting["managed_pid"], 4242)

            # 3. Rapid double-click blocked while starting
            res2 = launch_houdini_playground(port=19111)
            self.assertTrue(res2["ok"])
            self.assertFalse(res2["launched"])
            self.assertEqual(res2["status"], "starting")
            self.assertEqual(popen_mock.call_count, 1)

            # 4. Once bridge responds -> connected, launch blocked cleanly
            health_response = {
                "ok": True,
                "software": "houdini",
                "version": "22.0.368",
                "ui_available": True,
                "read_only": True,
            }
            st_conn = get_houdini_playground_status(port=19111)
            self.assertEqual(st_conn["status"], "connected")
            self.assertTrue(st_conn["bridge_connected"])
            self.assertEqual(st_conn["bridge_version"], "22.0.368")
            self.assertFalse(st_conn["can_launch"])

            res3 = launch_houdini_playground(port=19111)
            self.assertTrue(res3["ok"])
            self.assertFalse(res3["launched"])
            self.assertEqual(res3["status"], "connected")
            self.assertEqual(popen_mock.call_count, 1)

    def test_existing_unbridged_refuses_hijack_and_returns_clear_message(self) -> None:
        fake_exe = Path("houdini.exe")
        with (
            mock.patch.object(playground, "find_houdini_executable", return_value=fake_exe),
            mock.patch.object(playground, "_list_running_houdini_pids", return_value=[9001]),
            mock.patch.object(playground, "_probe_bridge_health", return_value=None),
            mock.patch.object(playground.subprocess, "Popen") as popen_mock,
        ):
            st = get_houdini_playground_status(port=18765)
            self.assertEqual(st["status"], "existing_unbridged")
            self.assertFalse(st["can_launch"])
            self.assertEqual(st["existing_processes"], 1)
            self.assertIn("不会强行接管", st["message"])
            self.assertIn("start_readonly_bridge", st["shell_snippet"])

            res = launch_houdini_playground(port=18765)
            self.assertFalse(res["ok"])
            self.assertFalse(res["launched"])
            self.assertEqual(res["status"], "existing_unbridged")
            self.assertIn("保存并关闭", res["message"])
            popen_mock.assert_not_called()

    def test_not_installed_returns_clear_error(self) -> None:
        with (
            mock.patch.object(playground, "find_houdini_executable", return_value=None),
            mock.patch.object(playground, "_list_running_houdini_pids", return_value=[]),
            mock.patch.object(playground, "_probe_bridge_health", return_value=None),
            mock.patch.object(playground.subprocess, "Popen") as popen_mock,
        ):
            st = get_houdini_playground_status(port=18765)
            self.assertEqual(st["status"], "not_installed")
            self.assertFalse(st["houdini_found"])
            self.assertFalse(st["can_launch"])
            self.assertIn("WISP_HOUDINI_EXE", st["message"])

            res = launch_houdini_playground(port=18765)
            self.assertFalse(res["ok"])
            self.assertFalse(res["launched"])
            self.assertEqual(res["status"], "not_installed")
            self.assertIn("WISP_HOUDINI_EXE", res["message"])
            popen_mock.assert_not_called()

    def test_starting_expires_after_timeout_or_process_exit(self) -> None:
        fake_exe = Path("houdini.exe")
        running_pids = [5555]
        with (
            mock.patch.object(playground, "find_houdini_executable", return_value=fake_exe),
            mock.patch.object(playground, "_list_running_houdini_pids", side_effect=lambda: list(running_pids)),
            mock.patch.object(playground, "_probe_bridge_health", return_value=None),
        ):
            with playground._launch_lock:
                playground._managed_pid = 5555
                playground._managed_started_at = time.monotonic() - (playground.STARTING_TIMEOUT_SECONDS + 5.0)
                playground._managed_pre_pids_empty = True

            # Timed out while process is still alive -> existing_unbridged
            st_timeout = get_houdini_playground_status(port=18765)
            self.assertEqual(st_timeout["status"], "existing_unbridged")

            # Managed process exited cleanly -> idle
            with playground._launch_lock:
                playground._managed_pid = 5555
                playground._managed_started_at = time.monotonic()
                playground._managed_pre_pids_empty = True
            running_pids.clear()
            st_exited = get_houdini_playground_status(port=18765)
            self.assertEqual(st_exited["status"], "idle")
            self.assertTrue(st_exited["can_launch"])


class TestAutoload123Resilience(unittest.TestCase):
    def test_123_py_suppresses_port_in_use_and_errors_without_raising(self) -> None:
        script_path = REPO_ROOT / "bridges" / "houdini" / "autoload" / "scripts" / "123.py"
        self.assertTrue(script_path.is_file())

        # Occupy a local loopback port to trigger OSError inside start_readonly_bridge
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            busy_port = int(blocker.getsockname()[1])

            env = build_houdini_launch_env(port=busy_port, repo_root=REPO_ROOT)
            proc = subprocess.run(
                [sys.executable, str(script_path)],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10.0,
                check=False,
            )
            # Must exit cleanly with code 0 (never raise unhandled exception)
            self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}")
            self.assertIn("[Wisp]", proc.stderr)


class TestAutoload123RealHython(unittest.TestCase):
    def test_123_py_autoload_in_real_hython_blank_scene(self) -> None:
        gui_exe = find_houdini_executable()
        hython_exe = _derive_hython_from_gui_exe(gui_exe)
        if hython_exe is None:
            self.skipTest("Local Houdini/hython not detected via find_houdini_executable()")

        port = _find_free_port()
        before_os_env = dict(os.environ)
        launch_env = build_houdini_launch_env(port=port, repo_root=REPO_ROOT)
        self.assertEqual(dict(os.environ), before_os_env)

        # hython executes scripts/123.py automatically during `import hou` / startup
        # when HOUDINI_PATH contains our temporary autoload directory.
        wait_script = (
            "import sys\n"
            "print('HYTHON_UP', flush=True)\n"
            "try:\n"
            "    sys.stdin.readline()\n"
            "finally:\n"
            "    try:\n"
            "        from bridges.houdini.hou_readonly_bridge import stop_readonly_bridge\n"
            "        stop_readonly_bridge()\n"
            "    except Exception:\n"
            "        pass\n"
        )

        proc = subprocess.Popen(
            [str(hython_exe), "-c", wait_script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=launch_env,
            cwd=str(REPO_ROOT),
        )
        try:
            assert proc.stdout is not None and proc.stdin is not None
            ready = False
            deadline = time.monotonic() + 25.0
            while time.monotonic() < deadline:
                line = proc.stdout.readline().decode("utf-8", errors="replace").strip()
                if line == "HYTHON_UP":
                    ready = True
                    break
                if proc.poll() is not None:
                    err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                    self.fail(f"hython exited early (code={proc.returncode}): {err}")
            self.assertTrue(ready, "Timed out waiting for hython startup")

            # Verify 123.py automatically started the read-only bridge on the requested port
            health = None
            probe_deadline = time.monotonic() + 8.0
            while time.monotonic() < probe_deadline:
                health = playground._probe_bridge_health(port, timeout=1.5)
                if health is not None:
                    break
                time.sleep(0.2)

            if health is None:
                err = ""
                if proc.poll() is not None and proc.stderr:
                    err = proc.stderr.read().decode("utf-8", errors="replace")
                self.fail(f"123.py autoload bridge did not respond on 127.0.0.1:{port}. stderr={err}")

            self.assertTrue(health["ok"])
            self.assertEqual(health["software"], "houdini")
            self.assertTrue(health["read_only"])

            # Verify blank scene snapshot is readable over loopback HTTP
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4.0)
            try:
                body = json.dumps({"max_nodes": 20}).encode("utf-8")
                conn.request(
                    "POST",
                    "/snapshot",
                    body=body,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
                )
                resp = conn.getresponse()
                snap = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertTrue(snap["ok"])
                self.assertEqual(snap["software"], "houdini")
                self.assertEqual(snap["network_path"], "/obj")
                self.assertIsInstance(snap["nodes"], list)
            finally:
                conn.close()
        finally:
            try:
                if proc.stdin:
                    proc.stdin.write(b"quit\n")
                    proc.stdin.flush()
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=10.0)
            except Exception:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    pass
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
