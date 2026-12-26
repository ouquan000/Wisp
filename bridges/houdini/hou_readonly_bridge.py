"""Lightweight read-only local HTTP bridge running inside Houdini 22 GUI / hython.

Security boundaries:
- Loopback only (127.0.0.1).
- Strict endpoint & parameter whitelist:
    GET  /health
    POST /heartbeat
    POST /snapshot
    POST /parm_folder_state
    POST /ui_anchors
- Zero write/eval/code-execution capability.
- Strict redaction of local disk paths, secrets, and long text (>120 chars).
- GUI thread-safe dispatch via hdefereval.executeInMainThreadWithResult with
  PySide6 QTimer main-thread queue fallback.
"""

from __future__ import annotations

import json
import math
import os
import queue
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

DEFAULT_BRIDGE_HOST = "127.0.0.1"
DEFAULT_BRIDGE_PORT = 18765
DEFAULT_MAX_NODES = 80
MAX_NODES_LIMIT = 200
DEFAULT_MAX_PANES = 32
MAX_PANES_LIMIT = 128
MAX_PARMS_PER_NODE = 30
MAX_REQUEST_BODY_BYTES = 65536
MAX_TEXT_LENGTH = 120

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
_SNAPSHOT_ALLOWED_KEYS = frozenset({"focus_node_types", "focus_parms", "max_nodes"})
_PARM_STATE_ALLOWED_KEYS = frozenset({"parm_name", "node_path", "node_type"})
_UI_ANCHORS_ALLOWED_KEYS = frozenset({"max_panes"})
_HEARTBEAT_ALLOWED_KEYS = frozenset()
_NODE_TYPE_CANONICAL_ALIASES: dict[str, str] = {
    "transform": "xform",
    "xform": "xform",
    "geometry": "geo",
    "geo": "geo",
    "attributewrangle": "attribwrangle",
    "attribute wrangle": "attribwrangle",
    "attribwrangle": "attribwrangle",
    "copy to points": "copytopoints",
    "copytopoints": "copytopoints",
    "poly bevel": "polybevel",
    "polybevel": "polybevel",
    "camera": "cam",
    "cam": "cam",
    "light": "hlight",
    "hlight": "hlight",
}
_PURE_OBJ_NODE_TYPES = frozenset(
    {
        "geo",
        "geometry",
        "cam",
        "camera",
        "hlight",
        "light",
        "envlight",
        "indirectlight",
        "ambient",
        "instance",
        "bone",
        "rivet",
        "switcher",
        "dopnet",
        "ropnet",
        "chopnet",
        "matnet",
        "shopnet",
        "cop2net",
        "topnet",
        "lopnet",
    }
)
_OBJ_COMPATIBLE_TYPES = _PURE_OBJ_NODE_TYPES | frozenset({"null", "subnet", "fetch"})

# Regexes for redacting local disk paths while keeping Houdini node paths (/obj/...) intact.
_WIN_PATH_RE = re.compile(
    r"""(?:file:///)?[A-Za-z]:[\\/][^\s"'<>|;,)}\]]*""",
)
_UNC_PATH_RE = re.compile(
    r"""\\\\[A-Za-z0-9._-]+\\[^\s"'<>|;,)}\]]*""",
)
_POSIX_DISK_PATH_RE = re.compile(
    r"""(?<![A-Za-z0-9_])/(?:Users|home|Volumes|mnt|root|var|tmp|opt|etc|private)(?:/[^\s"'<>|;,)}\]]*)?""",
)
_SECRET_TOKEN_RE = re.compile(
    r"""\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b""",
)

HOUDINI_SHELL_SNIPPET = (
    "import sys\n"
    "repo = r'<PATH_TO_WISP>'\n"
    "if repo not in sys.path: sys.path.insert(0, repo)\n"
    "from bridges.houdini.hou_readonly_bridge import start_readonly_bridge\n"
    "start_readonly_bridge()"
)

# Module-level server & main-thread dispatcher state
_state_lock = threading.RLock()
_server_instance: ThreadingHTTPServer | None = None
_server_thread: threading.Thread | None = None
_server_host: str = DEFAULT_BRIDGE_HOST
_server_port: int = DEFAULT_BRIDGE_PORT
_hou_headless_lock = threading.RLock()
_qt_dispatcher: _QtMainThreadDispatcher | None = None
_rev_lock = threading.Lock()
_scene_rev: int = 1
_watched_node_ids: set[int] = set()
_selection_cb_registered: bool = False
_last_state_sig: str = ""


def _bump_scene_rev(*_args: Any, **_kwargs: Any) -> None:
    global _scene_rev
    with _rev_lock:
        _scene_rev += 1


def _canonical_base_type(node_type: str) -> str:
    base = normalize_base_type(node_type)
    if not base:
        return ""
    if base in _NODE_TYPE_CANONICAL_ALIASES:
        return _NODE_TYPE_CANONICAL_ALIASES[base]
    compact = base.replace(" ", "").replace("_", "")
    return _NODE_TYPE_CANONICAL_ALIASES.get(compact, base)


def _node_base_type_matches(actual_type: str, target_type: str) -> bool:
    a = _canonical_base_type(actual_type)
    t = _canonical_base_type(target_type)
    return bool(a and t and a == t)


def _get_active_network_editor_tab(hou: Any) -> Any:
    try:
        if not hou.isUIAvailable():
            return None
        desktop = hou.ui.curDesktop()
        if desktop is None:
            return None
        ne_enum = getattr(getattr(hou, "paneTabType", None), "NetworkEditor", None)
        tabs = []
        for t in desktop.paneTabs():
            try:
                is_ne = (ne_enum is not None and t.type() == ne_enum) or _folder_type_name(t.type()) == "NetworkEditor"
            except Exception:
                is_ne = False
            if is_ne:
                tabs.append(t)
        if not tabs:
            return None
        return next((t for t in tabs if hasattr(t, "isCurrentTab") and t.isCurrentTab()), tabs[0])
    except Exception:
        return None


def _get_network_editor_pwd(hou: Any) -> str:
    ne = _get_active_network_editor_tab(hou)
    if ne is None:
        return ""
    try:
        pwd_node = ne.pwd()
        if pwd_node is not None:
            return str(sanitize_value(str(pwd_node.path())))
    except Exception:
        pass
    return ""


def _ensure_event_watchers(hou: Any, containers: list[Any]) -> None:
    """Attach lightweight read-only HOM event callbacks to increment `_scene_rev` in sub-ms."""
    global _selection_cb_registered
    try:
        if not _selection_cb_registered and hasattr(hou, "ui") and hasattr(hou.ui, "addSelectionCallback"):
            try:
                hou.ui.addSelectionCallback(lambda _sel: _bump_scene_rev())
                _selection_cb_registered = True
            except Exception:
                pass

        ev_enum = getattr(hou, "nodeEventType", None)
        if ev_enum is None:
            return
        parent_events = tuple(
            e
            for e in (
                getattr(ev_enum, "ChildCreated", None),
                getattr(ev_enum, "ChildDeleted", None),
                getattr(ev_enum, "ChildSelectionChanged", None),
            )
            if e is not None
        )
        child_events = tuple(
            e
            for e in (
                getattr(ev_enum, "ParmTupleChanged", None),
                getattr(ev_enum, "InputRewired", None),
                getattr(ev_enum, "FlagChanged", None),
            )
            if e is not None
        )
        for container in containers:
            if container is None:
                continue
            try:
                cid = int(container.sessionId()) if hasattr(container, "sessionId") else id(container)
                if parent_events and cid not in _watched_node_ids:
                    container.addEventCallback(parent_events, _bump_scene_rev)
                    _watched_node_ids.add(cid)
                for child in list(container.children())[:60]:
                    chid = int(child.sessionId()) if hasattr(child, "sessionId") else id(child)
                    if child_events and chid not in _watched_node_ids:
                        child.addEventCallback(child_events, _bump_scene_rev)
                        _watched_node_ids.add(chid)
            except Exception:
                continue
    except Exception:
        pass


def _collect_heartbeat_impl() -> dict[str, Any]:
    """Ultra-lightweight read-only heartbeat returning scene_rev, pwd, selection, and viewer state."""
    global _last_state_sig, _scene_rev
    hou = _import_hou()

    try:
        selected = list(hou.selectedNodes())
    except Exception:
        selected = []
    selected_paths = [str(sanitize_value(n.path())) for n in selected[:20]]

    pwd_str = _get_network_editor_pwd(hou)
    pwd_node = hou.node(pwd_str) if pwd_str else None
    obj_node = hou.node("/obj")
    watch_list = [x for x in (obj_node, pwd_node) if x is not None]
    if selected and selected[0].parent() is not None:
        watch_list.append(selected[0].parent())
    _ensure_event_watchers(hou, watch_list)

    viewer_state = ""
    try:
        if hou.isUIAvailable():
            desktop = hou.ui.curDesktop()
            sv_enum = getattr(getattr(hou, "paneTabType", None), "SceneViewer", None)
            if desktop is not None:
                for tab in desktop.paneTabs():
                    is_sv = (sv_enum is not None and tab.type() == sv_enum) or _folder_type_name(tab.type()) == "SceneViewer"
                    if is_sv:
                        if hasattr(tab, "currentState"):
                            viewer_state = str(sanitize_value(str(tab.currentState())))
                        if hasattr(tab, "isCurrentTab") and tab.isCurrentTab():
                            break
    except Exception:
        viewer_state = ""

    # Lightweight structural digest catches edge cases where HOM had no callback yet (e.g. entering empty container)
    child_sig: list[str] = []
    probe_net = pwd_node or (selected[0].parent() if selected else obj_node)
    if probe_net is not None:
        try:
            for ch in list(probe_net.children())[:60]:
                disp = "D" if _safe_flag(ch, "isDisplayFlagSet") else ""
                ins = len(ch.inputConnections() or ())
                child_sig.append(f"{ch.name()}:{disp}:{ins}")
        except Exception:
            pass
    sig = f"{pwd_str}|{'/'.join(selected_paths)}|{viewer_state}|{','.join(child_sig)}"
    with _rev_lock:
        if _last_state_sig and sig != _last_state_sig:
            _scene_rev += 1
        _last_state_sig = sig
        rev = _scene_rev

    return {
        "ok": True,
        "timestamp": time.time(),
        "scene_rev": rev,
        "pwd": pwd_str or (str(sanitize_value(probe_net.path())) if probe_net is not None else "/obj"),
        "selected_paths": selected_paths,
        "viewer_state": viewer_state,
    }


def get_bridge_port(port: int | None = None) -> int:
    """Resolve bridge port from explicit arg, WISP_HOUDINI_BRIDGE_PORT env, or default."""
    if port is not None:
        return int(port)
    env_val = os.environ.get("WISP_HOUDINI_BRIDGE_PORT", "").strip()
    if env_val:
        try:
            return int(env_val)
        except ValueError:
            pass
    return DEFAULT_BRIDGE_PORT


def normalize_base_type(node_type: str) -> str:
    """Strip '::version' suffix and lowercase a Houdini node type name."""
    if not node_type:
        return ""
    return str(node_type).split("::", 1)[0].strip().lower()


def sanitize_value(val: Any, _depth: int = 0) -> Any:
    """Strictly redact absolute disk paths, secrets, and long texts (>120 chars)."""
    if _depth > 6:
        return "<NESTED_TRUNCATED>"

    if val is None or isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return None
        return round(val, 6)
    if isinstance(val, str):
        if len(val) > MAX_TEXT_LENGTH:
            return f"<TEXT_LEN:{len(val)}>"
        redacted = _WIN_PATH_RE.sub("<LOCAL_PATH_REDACTED>", val)
        redacted = _UNC_PATH_RE.sub("<LOCAL_PATH_REDACTED>", redacted)
        redacted = _POSIX_DISK_PATH_RE.sub("<LOCAL_PATH_REDACTED>", redacted)
        redacted = _SECRET_TOKEN_RE.sub("<SECRET_REDACTED>", redacted)
        if len(redacted) > MAX_TEXT_LENGTH:
            return f"<TEXT_LEN:{len(val)}>"
        return redacted
    if isinstance(val, (list, tuple)):
        items = list(val)[:32]
        return [sanitize_value(item, _depth + 1) for item in items]
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(val.items()):
            if idx >= 32:
                break
            out[str(sanitize_value(str(k), _depth + 1))] = sanitize_value(v, _depth + 1)
        return out

    # Non-primitive objects (e.g. hou.Ramp, hou.Matrix4, etc.)
    type_name = type(val).__name__
    try:
        text = str(val)
    except Exception:
        return f"<{type_name}>"
    return sanitize_value(text, _depth + 1)


def _import_hou() -> Any:
    try:
        import hou  # type: ignore

        return hou
    except ImportError as exc:
        raise RuntimeError("Houdini 'hou' module is not available in this Python process.") from exc


class _QtMainThreadDispatcher:
    """Fallback main-thread dispatcher using PySide6.QtCore.QTimer for Houdini GUI."""

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple[Callable[[], Any], list[Any], list[BaseException], threading.Event]] = (
            queue.Queue()
        )
        self._timer: Any = None
        self._active = False

    def start(self) -> bool:
        try:
            from PySide6 import QtCore  # type: ignore
        except ImportError:
            return False

        app = QtCore.QCoreApplication.instance()
        if app is None:
            return False

        timer = QtCore.QTimer()
        timer.setInterval(15)
        timer.timeout.connect(self._drain)
        timer.start()
        self._timer = timer
        self._active = True
        return True

    def _drain(self) -> None:
        while True:
            try:
                fn, res_box, err_box, done = self._queue.get_nowait()
            except queue.Empty:
                break
            try:
                res_box.append(fn())
            except BaseException as exc:  # noqa: BLE001
                err_box.append(exc)
            finally:
                done.set()

    def call(self, fn: Callable[[], Any], timeout: float = 5.0) -> Any:
        if not self._active:
            raise RuntimeError("Qt main-thread dispatcher is not active.")
        res_box: list[Any] = []
        err_box: list[BaseException] = []
        done = threading.Event()
        self._queue.put((fn, res_box, err_box, done))
        if not done.wait(timeout=timeout):
            raise TimeoutError("Timed out waiting for Houdini Qt main thread.")
        if err_box:
            raise err_box[0]
        return res_box[0] if res_box else None

    def stop(self) -> None:
        self._active = False
        if self._timer is not None:
            try:
                self._timer.stop()
            except Exception:
                pass
            self._timer = None


def _run_in_hou_thread(fn: Callable[[], Any]) -> Any:
    """Execute a read-only `hou` callable safely on the appropriate thread."""
    hou = _import_hou()
    ui_available = False
    try:
        ui_available = bool(hou.isUIAvailable())
    except Exception:
        ui_available = False

    if not ui_available:
        with _hou_headless_lock:
            return fn()

    # In GUI mode, prefer hdefereval.executeInMainThreadWithResult, fallback to QTimer queue.
    # Import hdefereval separately so exceptions raised inside `fn()` are NEVER swallowed
    # or misreported as dispatcher unavailability.
    hdefereval_mod: Any = None
    try:
        import hdefereval  # type: ignore

        if hasattr(hdefereval, "executeInMainThreadWithResult"):
            hdefereval_mod = hdefereval
    except ImportError:
        hdefereval_mod = None

    if hdefereval_mod is not None:
        return hdefereval_mod.executeInMainThreadWithResult(fn)

    if _qt_dispatcher is not None and _qt_dispatcher._active:
        return _qt_dispatcher.call(fn)
    raise RuntimeError(
        "Houdini UI is active, but neither hdefereval nor PySide6 QTimer dispatcher is available."
    )


def _folder_type_name(folder_type_obj: Any) -> str:
    """Return canonical folder type name like 'Collapsible', 'Tabs', 'RadioButtons', 'Simple'."""
    if hasattr(folder_type_obj, "name") and callable(folder_type_obj.name):
        return str(folder_type_obj.name())
    text = str(folder_type_obj)
    if "." in text:
        return text.rsplit(".", 1)[-1]
    return text


def evaluate_folder_expansion(
    folder_type_name: str,
    eval_value: Any,
    folder_index: int,
) -> bool:
    """Compute exact folder expansion state per empirical Houdini 22 findings.

    - Collapsible: expanded iff eval()[0] == 1
    - Tabs / RadioButtons: expanded iff eval()[0] == folder_index
    - Simple: always expanded (True), never falsely reported collapsed
    - Other non-collapsible containers: default True
    """
    first_val = eval_value[0] if isinstance(eval_value, (tuple, list)) and len(eval_value) > 0 else eval_value
    if folder_type_name == "Collapsible":
        return bool(first_val == 1)
    if folder_type_name in ("Tabs", "RadioButtons"):
        return bool(first_val == folder_index)
    if folder_type_name == "Simple":
        return True
    return True


def inspect_parm_folders(parm: Any) -> tuple[list[dict[str, Any]], bool, str]:
    """Read containing folder chain and exact expansion state for a `hou.Parm`.

    Never uses `parm.isVisible()` as a proxy for folder expansion.
    """
    folders_out: list[dict[str, Any]] = []
    try:
        folder_names = list(parm.containingFolders())
    except Exception:
        folder_names = []

    try:
        folder_sets = list(parm.containingFolderSetParmTuples())
        folder_indices = list(parm.containingFolderIndices())
    except Exception:
        folder_sets = []
        folder_indices = []

    for pos, (folder_set, idx) in enumerate(zip(folder_sets, folder_indices)):
        try:
            tmpl = folder_set.parmTemplate()
            ftype_name = _folder_type_name(tmpl.folderType())
        except Exception:
            tmpl = None
            ftype_name = "Unknown"

        try:
            eval_val = folder_set.eval()
        except Exception:
            eval_val = (0,)

        display_name = ""
        if pos < len(folder_names) and folder_names[pos]:
            display_name = str(folder_names[pos])
        elif tmpl is not None:
            try:
                t_names = tmpl.folderNames()
                if 0 <= idx < len(t_names):
                    display_name = str(t_names[idx])
            except Exception:
                pass
        if not display_name:
            try:
                display_name = str(folder_set.name())
            except Exception:
                display_name = f"Folder_{idx}"

        expanded = evaluate_folder_expansion(ftype_name, eval_val, int(idx))
        folders_out.append(
            {
                "name": str(sanitize_value(display_name)),
                "type": ftype_name,
                "index": int(idx),
                "expanded": expanded,
            }
        )

    all_expanded = all(item["expanded"] for item in folders_out)
    first_collapsed = next((item["name"] for item in folders_out if not item["expanded"]), "")
    return folders_out, all_expanded, first_collapsed


def _extract_rect_xywh(geom: Any) -> tuple[float, float, float, float] | None:
    """Extract (x, y, w, h) from a 4-tuple/list or Qt QRect-like object."""
    if geom is None:
        return None
    if isinstance(geom, (tuple, list)) and len(geom) == 4:
        try:
            return (float(geom[0]), float(geom[1]), float(geom[2]), float(geom[3]))
        except (TypeError, ValueError):
            return None
    if hasattr(geom, "x") and hasattr(geom, "y") and hasattr(geom, "width") and hasattr(geom, "height"):
        try:
            x = geom.x() if callable(geom.x) else geom.x
            y = geom.y() if callable(geom.y) else geom.y
            w = geom.width() if callable(geom.width) else geom.width
            h = geom.height() if callable(geom.height) else geom.height
            return (float(x), float(y), float(w), float(h))
        except Exception:
            return None
    return None


def _xywh_to_x1y1x2y2(xywh: tuple[float, float, float, float] | None) -> list[int] | None:
    if xywh is None:
        return None
    x, y, w, h = xywh
    return [int(round(x)), int(round(y)), int(round(x + w)), int(round(y + h))]


def _get_win32_window_rect(hwnd: int) -> list[int] | None:
    """Read physical outer window rect [x1, y1, x2, y2] via Win32 GetWindowRect."""
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        import ctypes

        class _RECT(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        rect = _RECT()
        ok = ctypes.windll.user32.GetWindowRect(ctypes.c_void_p(int(hwnd)), ctypes.byref(rect))
        if ok:
            return [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)]
    except Exception:
        return None
    return None


def _get_win32_client_origin(hwnd: int) -> tuple[int, int] | None:
    """Read physical client-area top-left (x, y) via Win32 ClientToScreen."""
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        import ctypes

        class _POINT(ctypes.Structure):
            _fields_ = [
                ("x", ctypes.c_long),
                ("y", ctypes.c_long),
            ]

        pt = _POINT(0, 0)
        ok = ctypes.windll.user32.ClientToScreen(ctypes.c_void_p(int(hwnd)), ctypes.byref(pt))
        if ok:
            return (int(pt.x), int(pt.y))
    except Exception:
        return None
    return None


def _get_ui_geometry_context(hou: Any) -> dict[str, Any]:
    """Compute DPI scale, main window physical rect, and logical->physical mapper."""
    dpi_scale = 1.0
    main_win: Any = None
    try:
        qt_mod = getattr(hou, "qt", None)
        if qt_mod is not None and hasattr(qt_mod, "mainWindow"):
            main_win = qt_mod.mainWindow()
    except Exception:
        main_win = None

    if main_win is not None:
        try:
            if hasattr(main_win, "devicePixelRatioF"):
                dpr = float(main_win.devicePixelRatioF())
            elif hasattr(main_win, "devicePixelRatio"):
                dpr = float(main_win.devicePixelRatio())
            else:
                dpr = 1.0
            if not math.isnan(dpr) and not math.isinf(dpr) and dpr > 0.1:
                dpi_scale = round(dpr, 4)
        except Exception:
            dpi_scale = 1.0

    hwnd = 0
    if main_win is not None and hasattr(main_win, "winId"):
        try:
            hwnd = int(main_win.winId())
        except Exception:
            hwnd = 0

    win_rect_phys = _get_win32_window_rect(hwnd)
    client_origin_phys = _get_win32_client_origin(hwnd)

    frame_xywh: tuple[float, float, float, float] | None = None
    client_xywh: tuple[float, float, float, float] | None = None
    if main_win is not None:
        try:
            if hasattr(main_win, "frameGeometry"):
                frame_xywh = _extract_rect_xywh(main_win.frameGeometry())
        except Exception:
            frame_xywh = None
        try:
            if hasattr(main_win, "geometry"):
                client_xywh = _extract_rect_xywh(main_win.geometry())
        except Exception:
            client_xywh = None

    if win_rect_phys is None:
        ref_xywh = frame_xywh or client_xywh
        if ref_xywh is not None:
            rx, ry, rw, rh = ref_xywh
            win_rect_phys = [
                int(round(rx * dpi_scale)),
                int(round(ry * dpi_scale)),
                int(round((rx + rw) * dpi_scale)),
                int(round((ry + rh) * dpi_scale)),
            ]

    def _logical_to_physical(xywh: tuple[float, float, float, float] | None) -> list[int] | None:
        if xywh is None:
            return None
        x, y, w, h = xywh
        if client_origin_phys is not None and client_xywh is not None:
            cx, cy = client_xywh[0], client_xywh[1]
            px1 = int(round(client_origin_phys[0] + (x - cx) * dpi_scale))
            py1 = int(round(client_origin_phys[1] + (y - cy) * dpi_scale))
            px2 = int(round(px1 + w * dpi_scale))
            py2 = int(round(py1 + h * dpi_scale))
            return [px1, py1, px2, py2]
        if win_rect_phys is not None and frame_xywh is not None:
            fx, fy = frame_xywh[0], frame_xywh[1]
            px1 = int(round(win_rect_phys[0] + (x - fx) * dpi_scale))
            py1 = int(round(win_rect_phys[1] + (y - fy) * dpi_scale))
            px2 = int(round(px1 + w * dpi_scale))
            py2 = int(round(py1 + h * dpi_scale))
            return [px1, py1, px2, py2]
        return [
            int(round(x * dpi_scale)),
            int(round(y * dpi_scale)),
            int(round((x + w) * dpi_scale)),
            int(round((y + h) * dpi_scale)),
        ]

    return {
        "dpi_scale": dpi_scale,
        "main_window_rect_physical": win_rect_phys,
        "logical_to_physical": _logical_to_physical,
    }


def _get_parm_pane_rects(hou: Any) -> tuple[list[int] | None, list[int] | None, float]:
    """Return (rect_logical, rect_physical, dpi_scale) for the active Parameter pane."""
    try:
        if not hou.isUIAvailable():
            return None, None, 1.0
        geom_ctx = _get_ui_geometry_context(hou)
        dpi_scale = float(geom_ctx["dpi_scale"])
        desktop = hou.ui.curDesktop()
        if desktop is None:
            return None, None, dpi_scale
        parm_tabs = [t for t in desktop.paneTabs() if t.type() == hou.paneTabType.Parm]
        if not parm_tabs:
            return None, None, dpi_scale
        target_tab = next((t for t in parm_tabs if hasattr(t, "isCurrentTab") and t.isCurrentTab()), parm_tabs[0])
        xywh = _extract_rect_xywh(target_tab._qtScreenGeometry())
        if xywh is None:
            return None, None, dpi_scale
        rect_logical = _xywh_to_x1y1x2y2(xywh)
        rect_physical = geom_ctx["logical_to_physical"](xywh)
        return rect_logical, rect_physical, dpi_scale
    except Exception:
        return None, None, 1.0


def _get_parm_pane_rect(hou: Any) -> list[int] | None:
    """Return [x1, y1, x2, y2] (logical) for the active Parameter pane in GUI mode, else None."""
    rect_logical, _, _ = _get_parm_pane_rects(hou)
    return rect_logical


def _safe_flag(node: Any, method_name: str) -> bool:
    fn = getattr(node, method_name, None)
    if fn is None:
        return False
    try:
        return bool(fn())
    except Exception:
        return False


def _safe_messages(node: Any, method_name: str) -> list[str]:
    fn = getattr(node, method_name, None)
    if fn is None:
        return []
    try:
        raw = fn() or ()
        return [str(sanitize_value(str(m))) for m in raw if m]
    except Exception:
        return []


def _is_value_parm(parm: Any, hou: Any) -> bool:
    """Filter out UI-only folder/separator/label/button parms unless explicitly focused."""
    try:
        ptype = parm.parmTemplate().type()
        non_value_types = {
            hou.parmTemplateType.FolderSet,
            hou.parmTemplateType.Folder,
            hou.parmTemplateType.Separator,
            hou.parmTemplateType.Label,
            hou.parmTemplateType.Button,
        }
        return ptype not in non_value_types
    except Exception:
        return True


def _safe_parm_eval(parm: Any) -> Any:
    try:
        return sanitize_value(parm.eval())
    except Exception:
        try:
            return sanitize_value(parm.unexpandedString())
        except Exception:
            return None


def _safe_parm_is_default(parm: Any) -> bool:
    try:
        return bool(parm.isAtDefault())
    except Exception:
        return True


def _safe_parm_label(parm: Any) -> str:
    try:
        return str(sanitize_value(parm.description()))
    except Exception:
        try:
            return str(sanitize_value(parm.name()))
        except Exception:
            return ""


def _safe_node_type_label(node: Any) -> str:
    try:
        desc = node.type().description()
        if desc:
            return str(sanitize_value(str(desc)))
    except Exception:
        pass
    return ""


def _safe_parm_tuple_name(parm: Any) -> str:
    try:
        pt = parm.tuple()
        if pt is not None:
            return str(sanitize_value(str(pt.name())))
    except Exception:
        pass
    return ""


def _safe_parm_tuple_label(pt: Any) -> str:
    try:
        desc = pt.description()
        if desc:
            return str(sanitize_value(str(desc)))
    except Exception:
        pass
    try:
        if len(pt) > 0:
            return _safe_parm_label(pt[0])
    except Exception:
        pass
    try:
        return str(sanitize_value(str(pt.name())))
    except Exception:
        return ""


def _extract_menu_info(parm: Any, hou: Any) -> dict[str, str]:
    """Extract menu_token and menu_label for Menu/dropdown parameters."""
    try:
        tmpl = parm.parmTemplate()
    except Exception:
        return {}

    menu_items: tuple[str, ...] = ()
    menu_labels: tuple[str, ...] = ()
    is_menu_type = False
    try:
        menu_type = getattr(getattr(hou, "parmTemplateType", None), "Menu", None)
        if menu_type is not None and tmpl.type() == menu_type:
            is_menu_type = True
    except Exception:
        pass

    try:
        if hasattr(tmpl, "menuItems"):
            raw_items = tmpl.menuItems()
            if raw_items:
                menu_items = tuple(str(x) for x in raw_items)
    except Exception:
        menu_items = ()

    try:
        if hasattr(tmpl, "menuLabels"):
            raw_labels = tmpl.menuLabels()
            if raw_labels:
                menu_labels = tuple(str(x) for x in raw_labels)
    except Exception:
        menu_labels = ()

    if not is_menu_type and not menu_items:
        return {}

    raw_eval: Any = None
    try:
        raw_eval = parm.eval()
    except Exception:
        pass

    token = ""
    try:
        s = parm.evalAsString()
        if s is not None and str(s) != "":
            token = str(s)
    except Exception:
        token = ""

    idx: int | None = None
    if isinstance(raw_eval, int) and not isinstance(raw_eval, bool):
        if 0 <= raw_eval < len(menu_items) or 0 <= raw_eval < len(menu_labels):
            idx = raw_eval

    if idx is not None and 0 <= idx < len(menu_items):
        if not token or (token == str(raw_eval) and token not in menu_items):
            token = menu_items[idx]
    elif not token and isinstance(raw_eval, str):
        token = raw_eval

    if idx is None and token and menu_items:
        try:
            idx = menu_items.index(token)
        except ValueError:
            low_tok = token.lower()
            for i, item in enumerate(menu_items):
                if item.lower() == low_tok:
                    idx = i
                    break

    label = ""
    if idx is not None and 0 <= idx < len(menu_labels):
        label = menu_labels[idx]

    out: dict[str, str] = {}
    if token:
        out["menu_token"] = str(sanitize_value(token))
    if label:
        out["menu_label"] = str(sanitize_value(label))
    return out


def _collect_node_parms(
    node: Any,
    hou: Any,
    focus_parms_lower: set[str],
    max_parms: int = MAX_PARMS_PER_NODE,
) -> dict[str, dict[str, Any]]:
    """Collect focused and non-default parameters for a node (capped at max_parms)."""
    try:
        all_parms = list(node.parms())
    except Exception:
        return {}

    focused: list[Any] = []
    non_default: list[Any] = []
    seen_names: set[str] = set()

    for parm in all_parms:
        try:
            pname = str(parm.name())
        except Exception:
            continue
        if pname in seen_names:
            continue

        pname_l = pname.lower()
        label_l = _safe_parm_label(parm).lower()
        tuple_l = ""
        tuple_label_l = ""
        try:
            pt = parm.tuple()
            if pt is not None:
                tuple_l = str(pt.name()).lower()
                tuple_label_l = _safe_parm_tuple_label(pt).lower()
        except Exception:
            pass

        is_focused = bool(
            focus_parms_lower
            and (
                pname_l in focus_parms_lower
                or tuple_l in focus_parms_lower
                or label_l in focus_parms_lower
                or (tuple_label_l and tuple_label_l in focus_parms_lower)
            )
        )
        if is_focused:
            focused.append(parm)
            seen_names.add(pname)
            continue

        if not _is_value_parm(parm, hou):
            continue

        if not _safe_parm_is_default(parm):
            non_default.append(parm)
            seen_names.add(pname)

    chosen = (focused + non_default)[:max_parms]
    result: dict[str, dict[str, Any]] = {}
    multi_tuples: dict[str, Any] = {}

    for parm in chosen:
        pname = str(parm.name())
        folders, all_expanded, _ = inspect_parm_folders(parm)
        tname = _safe_parm_tuple_name(parm)
        entry: dict[str, Any] = {
            "value": _safe_parm_eval(parm),
            "label": _safe_parm_label(parm),
            "tuple_name": tname,
            "is_default": _safe_parm_is_default(parm),
            "folders": folders,
            "all_folders_expanded": all_expanded,
        }
        menu_info = _extract_menu_info(parm, hou)
        if menu_info:
            entry.update(menu_info)
        result[pname] = entry

        try:
            pt = parm.tuple()
            if pt is not None and len(pt) > 1 and _is_value_parm(pt[0], hou):
                pt_name = str(pt.name())
                if pt_name and pt_name not in multi_tuples:
                    multi_tuples[pt_name] = pt
        except Exception:
            pass

    # Add aggregated multi-component ParmTuple entries alongside scalar components
    for pt_name, pt in multi_tuples.items():
        if pt_name in result:
            continue
        try:
            comp_parms = list(pt)
            if len(comp_parms) <= 1:
                continue
            comp_values = [_safe_parm_eval(c) for c in comp_parms]
            comp_names = [str(sanitize_value(str(c.name()))) for c in comp_parms]
            try:
                is_def = bool(pt.isAtDefault())
            except Exception:
                is_def = all(_safe_parm_is_default(c) for c in comp_parms)
            folders, all_expanded, _ = inspect_parm_folders(comp_parms[0])
            result[pt_name] = {
                "value": comp_values,
                "is_tuple": True,
                "components": comp_names,
                "label": _safe_parm_tuple_label(pt),
                "is_default": is_def,
                "folders": folders,
                "all_folders_expanded": all_expanded,
            }
        except Exception:
            continue

    return result


def _resolve_target_network(hou: Any, selected: list[Any], focus_base_types: set[str]) -> Any:
    """Pick target network: OBJ-only focus -> /obj > selected node's parent > active NetworkEditor pwd > first non-empty geo > /obj."""
    canon_focus = {_canonical_base_type(t) for t in focus_base_types if t}
    has_pure_obj = any(t in _PURE_OBJ_NODE_TYPES for t in canon_focus)
    has_non_obj = any(t not in _OBJ_COMPATIBLE_TYPES for t in canon_focus)
    wants_obj_level = bool(canon_focus) and has_pure_obj and not has_non_obj

    if wants_obj_level:
        obj = hou.node("/obj")
        if obj is not None:
            return obj

    if selected:
        parent = selected[0].parent()
        if parent is not None:
            return parent

    ne_pwd = _get_network_editor_pwd(hou)
    if ne_pwd:
        ne_node = hou.node(ne_pwd)
        if ne_node is not None and ne_pwd != "/obj":
            return ne_node

    obj = hou.node("/obj")
    if obj is not None:
        non_empty_geos: list[Any] = []
        try:
            for child in obj.children():
                if _node_base_type_matches(child.type().name(), "geo"):
                    try:
                        if len(child.children()) > 0:
                            non_empty_geos.append(child)
                    except Exception:
                        pass
        except Exception:
            pass

        if non_empty_geos:
            if canon_focus:
                for geo in non_empty_geos:
                    try:
                        if any(_canonical_base_type(c.type().name()) in canon_focus for c in geo.children()):
                            return geo
                    except Exception:
                        pass
            return non_empty_geos[0]
        return obj

    return hou.node("/")


def _collect_health_impl() -> dict[str, Any]:
    hou = _import_hou()
    version = ""
    try:
        version = str(hou.applicationVersionString())
    except Exception:
        version = "unknown"
    ui_avail = False
    try:
        ui_avail = bool(hou.isUIAvailable())
    except Exception:
        ui_avail = False
    return {
        "ok": True,
        "software": "houdini",
        "version": version,
        "ui_available": ui_avail,
        "read_only": True,
    }


def _collect_snapshot_impl(
    focus_node_types: list[str] | None = None,
    focus_parms: list[str] | None = None,
    max_nodes: int = DEFAULT_MAX_NODES,
) -> dict[str, Any]:
    hou = _import_hou()

    clamped_max = max(1, min(int(max_nodes), MAX_NODES_LIMIT))
    focus_base_types = {normalize_base_type(t) for t in (focus_node_types or []) if str(t).strip()}
    focus_parms_lower = {str(p).strip().lower() for p in (focus_parms or []) if str(p).strip()}

    try:
        selected = list(hou.selectedNodes())
    except Exception:
        selected = []

    selected_summary = []
    selected_paths: set[str] = set()
    for node in selected:
        ntype = str(node.type().name())
        npath = str(sanitize_value(node.path()))
        selected_paths.add(npath)
        selected_summary.append(
            {
                "name": str(sanitize_value(node.name())),
                "path": npath,
                "type": ntype,
                "base_type": normalize_base_type(ntype),
                "type_label": _safe_node_type_label(node),
            }
        )

    target_net = _resolve_target_network(hou, selected, focus_base_types)
    network_path = str(sanitize_value(target_net.path())) if target_net is not None else "/"
    network_category = ""
    if target_net is not None:
        try:
            network_category = str(target_net.childTypeCategory().name())
        except Exception:
            try:
                network_category = str(target_net.type().category().name())
            except Exception:
                network_category = ""

    raw_children: list[Any] = []
    if target_net is not None:
        try:
            raw_children = list(target_net.children())
        except Exception:
            raw_children = []

    if len(raw_children) > clamped_max:
        prioritized: list[Any] = []
        others: list[Any] = []
        for child in raw_children:
            cpath = str(child.path())
            cbase = normalize_base_type(child.type().name())
            if cpath in selected_paths or cbase in focus_base_types:
                prioritized.append(child)
            else:
                others.append(child)
        children = (prioritized + others)[:clamped_max]
    else:
        children = raw_children

    nodes_out: list[dict[str, Any]] = []
    connections_out: list[dict[str, Any]] = []
    all_warnings: list[str] = []
    all_errors: list[str] = []

    for node in children:
        nname = str(sanitize_value(node.name()))
        npath = str(sanitize_value(node.path()))
        ntype = str(node.type().name())
        nbase = normalize_base_type(ntype)

        n_warnings = _safe_messages(node, "warnings")
        n_errors = _safe_messages(node, "errors")
        for w in n_warnings:
            all_warnings.append(f"{nname}: {w}")
        for e in n_errors:
            all_errors.append(f"{nname}: {e}")

        inputs_out: list[dict[str, Any]] = []
        try:
            conns = node.inputConnections() or ()
        except Exception:
            conns = ()
        for conn in conns:
            try:
                src = conn.inputNode()
                if src is None:
                    continue
                from_name = str(sanitize_value(src.name()))
                from_type = str(src.type().name())
                from_output = int(conn.outputIndex())
                input_idx = int(conn.inputIndex())
                inputs_out.append(
                    {
                        "input_index": input_idx,
                        "from_name": from_name,
                        "from_type": from_type,
                        "from_output": from_output,
                    }
                )
                connections_out.append(
                    {
                        "from_name": from_name,
                        "from_type": from_type,
                        "from_output": from_output,
                        "to_name": nname,
                        "to_type": ntype,
                        "to_input": input_idx,
                    }
                )
            except Exception:
                continue

        parms_out = _collect_node_parms(node, hou, focus_parms_lower, MAX_PARMS_PER_NODE)
        nodes_out.append(
            {
                "name": nname,
                "path": npath,
                "type": ntype,
                "base_type": nbase,
                "type_label": _safe_node_type_label(node),
                "display_flag": _safe_flag(node, "isDisplayFlagSet"),
                "render_flag": _safe_flag(node, "isRenderFlagSet"),
                "bypass": _safe_flag(node, "isBypassed"),
                "warnings": n_warnings,
                "errors": n_errors,
                "inputs": inputs_out,
                "parms": parms_out,
            }
        )

    version = ""
    try:
        version = str(hou.applicationVersionString())
    except Exception:
        version = "unknown"

    parm_rect_logical, parm_rect_physical, dpi_scale = _get_parm_pane_rects(hou)
    ne_pwd = _get_network_editor_pwd(hou)
    _ensure_event_watchers(hou, [x for x in (hou.node("/obj"), target_net) if x is not None])
    with _rev_lock:
        cur_rev = _scene_rev

    return {
        "ok": True,
        "timestamp": time.time(),
        "scene_rev": cur_rev,
        "software": "houdini",
        "version": version,
        "network_path": network_path,
        "network_editor_pwd": ne_pwd or network_path,
        "network_category": network_category,
        "selected_nodes": selected_summary,
        "nodes": nodes_out,
        "connections": connections_out,
        "parm_pane_rect": parm_rect_logical,
        "parm_pane_rect_physical": parm_rect_physical,
        "dpi_scale": dpi_scale,
        "warnings": all_warnings,
        "errors": all_errors,
    }


def _find_parm_on_node(node: Any, parm_name: str) -> Any:
    """Find a `hou.Parm` on a node by exact name, tuple name, or case-insensitive name/label."""
    parm = node.parm(parm_name)
    if parm is not None:
        return parm

    pt = node.parmTuple(parm_name)
    if pt is not None:
        try:
            if len(pt) > 0:
                return pt[0]
        except Exception:
            pass

    target_l = parm_name.strip().lower()
    try:
        for candidate in node.parms():
            if str(candidate.name()).lower() == target_l:
                return candidate
        for candidate in node.parms():
            if _safe_parm_label(candidate).lower() == target_l:
                return candidate
    except Exception:
        pass
    return None


def _resolve_node_for_parm(
    hou: Any,
    parm_name: str,
    node_path: str = "",
    node_type: str = "",
) -> Any:
    """Resolve target node for `/parm_folder_state` strictly read-only."""
    if node_path:
        return hou.node(node_path)

    target_base = normalize_base_type(node_type) if node_type else ""
    try:
        selected = list(hou.selectedNodes())
    except Exception:
        selected = []

    if target_base:
        for node in selected:
            if _node_base_type_matches(node.type().name(), target_base):
                return node
        target_net = _resolve_target_network(hou, selected, {target_base})
        if target_net is not None:
            try:
                for child in target_net.children():
                    if _node_base_type_matches(child.type().name(), target_base):
                        return child
            except Exception:
                pass
        # Bounded recursive search under /obj
        obj = hou.node("/obj")
        if obj is not None:
            try:
                for idx, sub in enumerate(obj.allSubChildren()):
                    if idx >= 500:
                        break
                    if _node_base_type_matches(sub.type().name(), target_base):
                        return sub
            except Exception:
                pass
        return None

    if selected:
        for node in selected:
            if _find_parm_on_node(node, parm_name) is not None:
                return node
        return selected[0]

    target_net = _resolve_target_network(hou, [], set())
    if target_net is not None:
        try:
            children = list(target_net.children())
        except Exception:
            children = []
        # Prefer display-flagged node first
        ordered = sorted(children, key=lambda n: not _safe_flag(n, "isDisplayFlagSet"))
        for child in ordered:
            if _find_parm_on_node(child, parm_name) is not None:
                return child
    return None


def _collect_parm_folder_state_impl(
    parm_name: str,
    node_path: str = "",
    node_type: str = "",
) -> dict[str, Any]:
    hou = _import_hou()
    clean_parm_name = str(parm_name or "").strip()
    if not clean_parm_name:
        return {"ok": False, "error": "parm_name is required"}

    node = _resolve_node_for_parm(
        hou,
        parm_name=clean_parm_name,
        node_path=str(node_path or "").strip(),
        node_type=str(node_type or "").strip(),
    )
    if node is None:
        return {
            "ok": False,
            "error": "target node not found",
            "node_path": str(sanitize_value(node_path or "")),
            "node_type": str(sanitize_value(node_type or "")),
            "parm_name": str(sanitize_value(clean_parm_name)),
        }

    parm = _find_parm_on_node(node, clean_parm_name)
    if parm is None:
        return {
            "ok": False,
            "error": f"parameter '{clean_parm_name}' not found on node",
            "node_path": str(sanitize_value(node.path())),
            "node_type": str(node.type().name()),
            "parm_name": str(sanitize_value(clean_parm_name)),
        }

    folders, all_expanded, first_collapsed = inspect_parm_folders(parm)
    try:
        is_visible_rule = bool(parm.isVisible())
    except Exception:
        is_visible_rule = True

    parm_rect_logical, parm_rect_physical, dpi_scale = _get_parm_pane_rects(hou)
    resp: dict[str, Any] = {
        "ok": True,
        "node_path": str(sanitize_value(node.path())),
        "node_type": str(node.type().name()),
        "parm_name": str(sanitize_value(parm.name())),
        "parm_label": _safe_parm_label(parm),
        "value": _safe_parm_eval(parm),
        "is_visible_rule": is_visible_rule,
        "folders": folders,
        "all_folders_expanded": all_expanded,
        "first_collapsed_folder": first_collapsed,
        "parm_pane_rect": parm_rect_logical,
        "parm_pane_rect_physical": parm_rect_physical,
        "dpi_scale": dpi_scale,
    }

    try:
        pt = parm.tuple()
        if pt is not None and len(pt) > 1:
            resp["tuple_name"] = str(sanitize_value(str(pt.name())))
            resp["tuple_value"] = [_safe_parm_eval(c) for c in pt]
    except Exception:
        pass

    menu_info = _extract_menu_info(parm, hou)
    if menu_info:
        resp.update(menu_info)

    return resp


def _try_bool_methods(obj: Any, method_names: tuple[str, ...], default: bool = True) -> bool:
    for mname in method_names:
        fn = getattr(obj, mname, None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                continue
    return default


def _collect_ui_anchors_impl(max_panes: int = DEFAULT_MAX_PANES) -> dict[str, Any]:
    """Read-only collection of Houdini desktop panes and SceneViewer physical UI anchors."""
    hou = _import_hou()
    clamped_panes = max(1, min(int(max_panes), MAX_PANES_LIMIT))

    version = ""
    try:
        version = str(sanitize_value(str(hou.applicationVersionString())))
    except Exception:
        version = "unknown"

    ui_avail = False
    try:
        ui_avail = bool(hou.isUIAvailable())
    except Exception:
        ui_avail = False

    empty_scene_viewer: dict[str, Any] = {
        "present": False,
        "current_state": "",
        "viewport_type": "",
        "show_selection_bar": False,
        "show_display_bar": False,
        "show_operation_bar": False,
        "show_stowbars": False,
        "pane_rect_physical": None,
        "left_toolbar_rect_physical": None,
        "right_display_bar_rect_physical": None,
        "left_stow_rect_physical": None,
        "right_stow_rect_physical": None,
    }

    empty_network_editor: dict[str, Any] = {
        "present": False,
        "pwd": "",
        "pane_rect_physical": None,
        "canvas_rect_physical": None,
        "nodes": [],
    }

    if not ui_avail:
        return {
            "ok": True,
            "software": "houdini",
            "version": version,
            "ui_available": False,
            "desktop_name": "",
            "dpi_scale": 1.0,
            "main_window_rect_physical": None,
            "panes": [],
            "scene_viewer": empty_scene_viewer,
            "network_editor": empty_network_editor,
        }

    geom_ctx = _get_ui_geometry_context(hou)
    dpi_scale = float(geom_ctx["dpi_scale"])
    main_win_rect_phys = geom_ctx["main_window_rect_physical"]
    to_phys = geom_ctx["logical_to_physical"]

    desktop: Any = None
    try:
        desktop = hou.ui.curDesktop()
    except Exception:
        desktop = None

    desktop_name = ""
    if desktop is not None:
        try:
            desktop_name = str(sanitize_value(str(desktop.name())))
        except Exception:
            desktop_name = ""

    panes_out: list[dict[str, Any]] = []
    sv_tab: Any = None
    sv_rect_phys: list[int] | None = None
    ne_tab: Any = None
    ne_rect_phys: list[int] | None = None

    raw_tabs: list[Any] = []
    if desktop is not None:
        try:
            raw_tabs = list(desktop.paneTabs())[:clamped_panes]
        except Exception:
            raw_tabs = []

    sv_enum = getattr(getattr(hou, "paneTabType", None), "SceneViewer", None)
    ne_enum = getattr(getattr(hou, "paneTabType", None), "NetworkEditor", None)

    for tab in raw_tabs:
        try:
            tab_name = str(sanitize_value(str(tab.name())))
        except Exception:
            tab_name = ""

        try:
            tab_type_obj = tab.type()
            tab_type = str(sanitize_value(_folder_type_name(tab_type_obj)))
        except Exception:
            tab_type_obj = None
            tab_type = ""

        try:
            is_current = bool(tab.isCurrentTab()) if hasattr(tab, "isCurrentTab") else False
        except Exception:
            is_current = False

        pwd_str = ""
        if hasattr(tab, "pwd"):
            try:
                pwd_node = tab.pwd()
                if pwd_node is not None:
                    pwd_str = str(sanitize_value(str(pwd_node.path())))
            except Exception:
                pwd_str = ""

        xywh: tuple[float, float, float, float] | None = None
        try:
            if hasattr(tab, "_qtScreenGeometry"):
                xywh = _extract_rect_xywh(tab._qtScreenGeometry())
        except Exception:
            xywh = None

        rect_logical = _xywh_to_x1y1x2y2(xywh)
        rect_physical = to_phys(xywh)

        panes_out.append(
            {
                "name": tab_name,
                "type": tab_type,
                "is_current": is_current,
                "pwd": pwd_str,
                "rect_logical": rect_logical,
                "rect_physical": rect_physical,
            }
        )

        is_sv = (sv_enum is not None and tab_type_obj == sv_enum) or tab_type == "SceneViewer"
        if is_sv and (sv_tab is None or is_current):
            sv_tab = tab
            sv_rect_phys = rect_physical

        is_ne = (ne_enum is not None and tab_type_obj == ne_enum) or tab_type == "NetworkEditor"
        if is_ne and (ne_tab is None or is_current):
            ne_tab = tab
            ne_rect_phys = rect_physical

    scene_viewer_out = dict(empty_scene_viewer)
    if sv_tab is not None:
        current_state = ""
        try:
            if hasattr(sv_tab, "currentState"):
                current_state = str(sanitize_value(str(sv_tab.currentState())))
        except Exception:
            current_state = ""

        viewport_type = ""
        try:
            if hasattr(sv_tab, "curViewport"):
                vp = sv_tab.curViewport()
                if vp is not None and hasattr(vp, "type"):
                    viewport_type = str(sanitize_value(_folder_type_name(vp.type())))
        except Exception:
            viewport_type = ""

        show_selection_bar = _try_bool_methods(
            sv_tab,
            ("isShowingSelectionBar",),
            default=True,
        )
        show_display_bar = _try_bool_methods(
            sv_tab,
            ("isShowingDisplayOptionsBar", "isShowingDisplayBar"),
            default=True,
        )
        show_operation_bar = _try_bool_methods(
            sv_tab,
            ("isShowingOperationControlsBar", "isShowingOperationBar"),
            default=True,
        )
        show_stowbars = _try_bool_methods(
            sv_tab,
            ("isShowingStowbars", "isShowingStowBars"),
            default=True,
        )

        left_toolbar_rect: list[int] | None = None
        right_display_rect: list[int] | None = None
        left_stow_rect: list[int] | None = None
        right_stow_rect: list[int] | None = None

        if sv_rect_phys is not None and len(sv_rect_phys) == 4:
            px1, py1, px2, py2 = sv_rect_phys
            top_pad = int(round(48 * dpi_scale))
            bar_w = int(round(46 * dpi_scale))
            stow_w = max(8, int(round(16 * dpi_scale)))
            y_top = min(py1 + top_pad, py2)

            if show_selection_bar:
                left_toolbar_rect = [px1, y_top, min(px1 + bar_w, px2), py2]
            if show_display_bar:
                right_display_rect = [max(px2 - bar_w, px1), y_top, px2, py2]
            left_stow_rect = [px1, y_top, min(px1 + stow_w, px2), py2]
            right_stow_rect = [max(px2 - stow_w, px1), y_top, px2, py2]

        scene_viewer_out = {
            "present": True,
            "current_state": current_state,
            "viewport_type": viewport_type,
            "show_selection_bar": show_selection_bar,
            "show_display_bar": show_display_bar,
            "show_operation_bar": show_operation_bar,
            "show_stowbars": show_stowbars,
            "pane_rect_physical": sv_rect_phys,
            "left_toolbar_rect_physical": left_toolbar_rect,
            "right_display_bar_rect_physical": right_display_rect,
            "left_stow_rect_physical": left_stow_rect,
            "right_stow_rect_physical": right_stow_rect,
        }

    network_editor_out = _collect_network_editor_anchors(ne_tab, ne_rect_phys, dpi_scale)

    return {
        "ok": True,
        "software": "houdini",
        "version": version,
        "ui_available": True,
        "desktop_name": desktop_name,
        "dpi_scale": dpi_scale,
        "main_window_rect_physical": main_win_rect_phys,
        "panes": panes_out,
        "scene_viewer": scene_viewer_out,
        "network_editor": network_editor_out,
    }


def _collect_network_editor_anchors(
    ne_tab: Any,
    ne_rect_phys: list[int] | None,
    dpi_scale: float,
) -> dict[str, Any]:
    """Compute physical screen coordinates for visible NetworkEditor nodes, display flags, and ports.

    Uses empirically verified Houdini 22 HOM `NetworkEditor.posToScreen()` + `screenBounds()`.
    Strictly clips against the inner canvas rect so off-canvas nodes NEVER draw over top menus.
    """
    empty: dict[str, Any] = {
        "present": False,
        "pwd": "",
        "pane_rect_physical": ne_rect_phys,
        "canvas_rect_physical": None,
        "nodes": [],
    }
    if ne_tab is None or ne_rect_phys is None or len(ne_rect_phys) != 4:
        return empty

    pwd_node: Any = None
    pwd_str = ""
    try:
        pwd_node = ne_tab.pwd()
        if pwd_node is not None:
            pwd_str = str(sanitize_value(str(pwd_node.path())))
    except Exception:
        pwd_node = None

    px1, py1, px2, py2 = (int(v) for v in ne_rect_phys)
    pane_w = max(1, px2 - px1)
    pane_h = max(1, py2 - py1)

    # Estimate inner canvas rect from screenBounds() (canvas sits at bottom of pane, below path/menu bar)
    sb_w = float(pane_w)
    sb_h = float(pane_h)
    try:
        sb = ne_tab.screenBounds()
        if sb is not None:
            sb_size = sb.size()
            if sb_size is not None and float(sb_size.x()) > 20 and float(sb_size.y()) > 20:
                sb_w = float(sb_size.x())
                sb_h = float(sb_size.y())
    except Exception:
        pass

    scale_x = pane_w / sb_w if sb_w > 1 else 1.0
    # When Qt already returns physical pixels (H22 @ 150% DPI), sb_w ~= pane_w so scale_x ~= 1.0.
    # Avoid blind DPI multiplication; align canvas bottom to pane bottom (py2) with header offset.
    if abs(scale_x - 1.0) <= 0.12:
        sx = 1.0
        sy = 1.0
    else:
        sx = scale_x
        sy = scale_x

    canvas_h_px = min(pane_h, int(round(sb_h * sy)))
    canvas_top = max(py1, py2 - canvas_h_px)
    canvas_rect = [px1, canvas_top, px2, py2]

    nodes_out: list[dict[str, Any]] = []
    if pwd_node is not None and hasattr(ne_tab, "posToScreen"):
        try:
            children = list(pwd_node.children())[:80]
        except Exception:
            children = []
        for child in children:
            try:
                pos = child.position()
                size = child.size()
                bl = ne_tab.posToScreen(pos)
                tr = ne_tab.posToScreen(pos + size)
                nx1 = int(round(px1 + float(bl.x()) * sx))
                nx2 = int(round(px1 + float(tr.x()) * sx))
                ny1 = int(round(py2 - float(tr.y()) * sy))
                ny2 = int(round(py2 - float(bl.y()) * sy))
                if nx2 < nx1:
                    nx1, nx2 = nx2, nx1
                if ny2 < ny1:
                    ny1, ny2 = ny2, ny1
                nw = max(4, nx2 - nx1)
                nh = max(4, ny2 - ny1)

                # Strict inner-canvas visibility check (guard against drawing onto menu/param bars!)
                in_canvas = (
                    nx1 >= canvas_rect[0] - 4
                    and nx2 <= canvas_rect[2] + 4
                    and ny1 >= canvas_rect[1] + 4
                    and ny2 <= canvas_rect[3] - 4
                )

                # Blue Display Flag sits on right 78%-100% strip of SOP/OBJ node rectangle
                df_x1 = nx1 + int(round(nw * 0.78))
                display_flag_rect = [df_x1, ny1, nx2, ny2]

                # Input/output connection dots sit just above top edge / below bottom edge
                dot_r = max(6, int(round(min(nw, nh) * 0.32)))
                mid_x = (nx1 + nx2) // 2
                try:
                    n_inputs = max(1, min(4, int(child.type().maxNumInputs() or 1)))
                except Exception:
                    n_inputs = 1
                input_rects: list[list[int]] = []
                for inp_i in range(n_inputs):
                    if n_inputs == 1:
                        ix = mid_x
                    else:
                        frac = (inp_i + 1) / float(n_inputs + 1)
                        ix = nx1 + int(round(nw * frac))
                    input_rects.append([ix - dot_r, ny1 - dot_r * 2, ix + dot_r, ny1 + 2])
                output_rects = [[mid_x - dot_r, ny2 - 2, mid_x + dot_r, ny2 + dot_r * 2]]

                ntype = str(child.type().name())
                nodes_out.append(
                    {
                        "name": str(sanitize_value(child.name())),
                        "path": str(sanitize_value(child.path())),
                        "type": ntype,
                        "base_type": normalize_base_type(ntype),
                        "display_flag": _safe_flag(child, "isDisplayFlagSet"),
                        "selected": _safe_flag(child, "isSelected"),
                        "in_canvas": bool(in_canvas),
                        "rect_physical": [nx1, ny1, nx2, ny2],
                        "display_flag_rect_physical": display_flag_rect,
                        "input_port_rects_physical": input_rects,
                        "output_port_rects_physical": output_rects,
                    }
                )
            except Exception:
                continue

    return {
        "present": True,
        "pwd": pwd_str,
        "pane_rect_physical": ne_rect_phys,
        "canvas_rect_physical": canvas_rect,
        "nodes": nodes_out,
    }


def _build_handler_class(
    health_fn: Callable[[], dict[str, Any]] | None = None,
    heartbeat_fn: Callable[[], dict[str, Any]] | None = None,
    snapshot_fn: Callable[[list[str] | None, list[str] | None, int], dict[str, Any]] | None = None,
    parm_state_fn: Callable[[str, str, str], dict[str, Any]] | None = None,
    ui_anchors_fn: Callable[[int], dict[str, Any]] | None = None,
) -> type[BaseHTTPRequestHandler]:
    """Create a strict read-only HTTP request handler class."""

    _health = health_fn or (lambda: _run_in_hou_thread(_collect_health_impl))
    _heartbeat = heartbeat_fn or (lambda: _run_in_hou_thread(_collect_heartbeat_impl))
    _snapshot = snapshot_fn or (
        lambda focus_types, focus_parms, max_nodes: _run_in_hou_thread(
            lambda: _collect_snapshot_impl(focus_types, focus_parms, max_nodes)
        )
    )
    _parm_state = parm_state_fn or (
        lambda parm_name, node_path, node_type: _run_in_hou_thread(
            lambda: _collect_parm_folder_state_impl(parm_name, node_path, node_type)
        )
    )
    _ui_anchors = ui_anchors_fn or (
        lambda max_panes: _run_in_hou_thread(
            lambda: _collect_ui_anchors_impl(max_panes)
        )
    )

    class _ReadOnlyBridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Silence default stderr access logs inside Houdini console.
            return

        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _clean_path(self) -> str:
            return self.path.split("?", 1)[0].rstrip("/") or "/"

        def _read_json_body(self) -> tuple[dict[str, Any] | None, str | None]:
            raw_len = self.headers.get("Content-Length", "0").strip()
            try:
                content_length = int(raw_len)
            except ValueError:
                return None, "invalid Content-Length header"
            if content_length < 0 or content_length > MAX_REQUEST_BODY_BYTES:
                return None, "request body too large"
            if content_length == 0:
                return {}, None
            raw = self.rfile.read(content_length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception:
                return None, "invalid JSON payload"
            if not isinstance(parsed, dict):
                return None, "JSON payload must be an object"
            return parsed, None

        def _drain_small_body(self) -> None:
            raw_len = self.headers.get("Content-Length", "0").strip()
            try:
                content_length = int(raw_len)
            except ValueError:
                return
            if 0 < content_length <= MAX_REQUEST_BODY_BYTES:
                try:
                    self.rfile.read(content_length)
                except Exception:
                    pass

        def _reject_disallowed(self) -> None:
            # Drain small unread body before Connection: close so Windows loopback doesn't emit TCP RST (WinError 10053)
            self._drain_small_body()
            path = self._clean_path()
            if path in ("/health", "/heartbeat", "/snapshot", "/parm_folder_state", "/ui_anchors"):
                self._send_json(405, {"ok": False, "error": "method not allowed on read-only endpoint"})
            else:
                self._send_json(403, {"ok": False, "error": "forbidden: non-whitelist read-only endpoint"})

        def do_GET(self) -> None:  # noqa: N802
            path = self._clean_path()
            if path != "/health":
                self._reject_disallowed()
                return
            try:
                data = _health()
                self._send_json(200, data)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(sanitize_value(str(exc)))})

        def do_POST(self) -> None:  # noqa: N802
            path = self._clean_path()
            if path not in ("/heartbeat", "/snapshot", "/parm_folder_state", "/ui_anchors"):
                self._reject_disallowed()
                return

            payload, err = self._read_json_body()
            if err is not None or payload is None:
                self._send_json(400, {"ok": False, "error": err or "bad request"})
                return

            if path == "/heartbeat":
                unknown = set(payload.keys()) - _HEARTBEAT_ALLOWED_KEYS
                if unknown:
                    self._send_json(
                        400,
                        {"ok": False, "error": f"disallowed parameters: {sorted(unknown)}"},
                    )
                    return
                try:
                    data = _heartbeat()
                    self._send_json(200, data)
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(sanitize_value(str(exc)))})
                return

            if path == "/snapshot":
                unknown = set(payload.keys()) - _SNAPSHOT_ALLOWED_KEYS
                if unknown:
                    self._send_json(
                        400,
                        {"ok": False, "error": f"disallowed parameters: {sorted(unknown)}"},
                    )
                    return

                focus_types = payload.get("focus_node_types")
                focus_parms = payload.get("focus_parms")
                max_nodes = payload.get("max_nodes", DEFAULT_MAX_NODES)

                if focus_types is not None and not isinstance(focus_types, list):
                    self._send_json(400, {"ok": False, "error": "focus_node_types must be a list"})
                    return
                if focus_parms is not None and not isinstance(focus_parms, list):
                    self._send_json(400, {"ok": False, "error": "focus_parms must be a list"})
                    return
                try:
                    max_nodes_int = int(max_nodes)
                except (TypeError, ValueError):
                    self._send_json(400, {"ok": False, "error": "max_nodes must be an integer"})
                    return

                try:
                    data = _snapshot(
                        [str(x) for x in focus_types] if focus_types is not None else None,
                        [str(x) for x in focus_parms] if focus_parms is not None else None,
                        max_nodes_int,
                    )
                    self._send_json(200, data)
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(sanitize_value(str(exc)))})
                return

            if path == "/parm_folder_state":
                unknown = set(payload.keys()) - _PARM_STATE_ALLOWED_KEYS
                if unknown:
                    self._send_json(
                        400,
                        {"ok": False, "error": f"disallowed parameters: {sorted(unknown)}"},
                    )
                    return

                parm_name = payload.get("parm_name")
                if not isinstance(parm_name, str) or not parm_name.strip():
                    self._send_json(400, {"ok": False, "error": "parm_name must be a non-empty string"})
                    return
                node_path = payload.get("node_path", "")
                node_type = payload.get("node_type", "")
                if not isinstance(node_path, str) or not isinstance(node_type, str):
                    self._send_json(400, {"ok": False, "error": "node_path and node_type must be strings"})
                    return

                try:
                    data = _parm_state(parm_name.strip(), node_path.strip(), node_type.strip())
                    self._send_json(200, data)
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(sanitize_value(str(exc)))})
                return

            if path == "/ui_anchors":
                unknown = set(payload.keys()) - _UI_ANCHORS_ALLOWED_KEYS
                if unknown:
                    self._send_json(
                        400,
                        {"ok": False, "error": f"disallowed parameters: {sorted(unknown)}"},
                    )
                    return

                raw_max_panes = payload.get("max_panes", DEFAULT_MAX_PANES)
                if isinstance(raw_max_panes, bool):
                    self._send_json(400, {"ok": False, "error": "max_panes must be an integer"})
                    return
                try:
                    max_panes_int = int(raw_max_panes)
                except (TypeError, ValueError):
                    self._send_json(400, {"ok": False, "error": "max_panes must be an integer"})
                    return

                try:
                    data = _ui_anchors(max_panes_int)
                    self._send_json(200, data)
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(sanitize_value(str(exc)))})
                return

        def do_PUT(self) -> None:  # noqa: N802
            self._reject_disallowed()

        def do_DELETE(self) -> None:  # noqa: N802
            self._reject_disallowed()

        def do_PATCH(self) -> None:  # noqa: N802
            self._reject_disallowed()

        def do_HEAD(self) -> None:  # noqa: N802
            self._reject_disallowed()

        def do_OPTIONS(self) -> None:  # noqa: N802
            self._reject_disallowed()

    return _ReadOnlyBridgeHandler


def start_readonly_bridge(
    host: str = DEFAULT_BRIDGE_HOST,
    port: int | None = None,
    *,
    _health_fn: Callable[[], dict[str, Any]] | None = None,
    _heartbeat_fn: Callable[[], dict[str, Any]] | None = None,
    _snapshot_fn: Callable[[list[str] | None, list[str] | None, int], dict[str, Any]] | None = None,
    _parm_state_fn: Callable[[str, str, str], dict[str, Any]] | None = None,
    _ui_anchors_fn: Callable[[int], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Start the local read-only Houdini bridge server on 127.0.0.1."""
    global _server_instance, _server_thread, _server_host, _server_port, _qt_dispatcher

    clean_host = str(host or DEFAULT_BRIDGE_HOST).strip()
    if clean_host not in _LOOPBACK_HOSTS:
        raise ValueError(f"Security restriction: bridge must bind to loopback only, got '{clean_host}'.")
    bind_host = "127.0.0.1"
    resolved_port = get_bridge_port(port)

    with _state_lock:
        if _server_instance is not None:
            return {
                "ok": True,
                "already_running": True,
                "host": _server_host,
                "port": _server_port,
                "read_only": True,
            }

        # Prepare fallback QTimer dispatcher when running inside Houdini GUI
        try:
            hou = _import_hou()
            if hou.isUIAvailable():
                disp = _QtMainThreadDispatcher()
                if disp.start():
                    _qt_dispatcher = disp
        except Exception:
            pass

        handler_cls = _build_handler_class(
            health_fn=_health_fn,
            heartbeat_fn=_heartbeat_fn,
            snapshot_fn=_snapshot_fn,
            parm_state_fn=_parm_state_fn,
            ui_anchors_fn=_ui_anchors_fn,
        )
        server = ThreadingHTTPServer((bind_host, resolved_port), handler_cls)
        server.daemon_threads = True
        actual_port = int(server.server_address[1])

        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="WispHoudiniReadOnlyBridge",
            daemon=True,
        )
        thread.start()

        _server_instance = server
        _server_thread = thread
        _server_host = bind_host
        _server_port = actual_port

        return {
            "ok": True,
            "already_running": False,
            "host": bind_host,
            "port": actual_port,
            "read_only": True,
        }


def stop_readonly_bridge() -> dict[str, Any]:
    """Stop the local read-only Houdini bridge server cleanly."""
    global _server_instance, _server_thread, _qt_dispatcher

    with _state_lock:
        server = _server_instance
        thread = _server_thread
        dispatcher = _qt_dispatcher
        _server_instance = None
        _server_thread = None
        _qt_dispatcher = None

    if server is not None:
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
    if thread is not None and thread.is_alive():
        thread.join(timeout=2.0)
    if dispatcher is not None:
        dispatcher.stop()

    return {"ok": True, "stopped": server is not None}
