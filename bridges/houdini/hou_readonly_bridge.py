"""Lightweight read-only local HTTP bridge running inside Houdini 22 GUI / hython.

Security boundaries:
- Loopback only (127.0.0.1).
- Strict endpoint & parameter whitelist:
    GET  /health
    POST /snapshot
    POST /parm_folder_state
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
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

DEFAULT_BRIDGE_HOST = "127.0.0.1"
DEFAULT_BRIDGE_PORT = 18765
DEFAULT_MAX_NODES = 80
MAX_NODES_LIMIT = 200
MAX_PARMS_PER_NODE = 30
MAX_REQUEST_BODY_BYTES = 65536
MAX_TEXT_LENGTH = 120

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
_SNAPSHOT_ALLOWED_KEYS = frozenset({"focus_node_types", "focus_parms", "max_nodes"})
_PARM_STATE_ALLOWED_KEYS = frozenset({"parm_name", "node_path", "node_type"})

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
    try:
        import hdefereval  # type: ignore

        return hdefereval.executeInMainThreadWithResult(fn)
    except Exception:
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


def _get_parm_pane_rect(hou: Any) -> list[int] | None:
    """Return [x1, y1, x2, y2] for the active Parameter pane in GUI mode, else None."""
    try:
        if not hou.isUIAvailable():
            return None
        desktop = hou.ui.curDesktop()
        if desktop is None:
            return None
        parm_tabs = [t for t in desktop.paneTabs() if t.type() == hou.paneTabType.Parm]
        if not parm_tabs:
            return None
        # Prefer currently visible/active parm tab
        target_tab = next((t for t in parm_tabs if hasattr(t, "isCurrentTab") and t.isCurrentTab()), parm_tabs[0])
        geom = target_tab._qtScreenGeometry()
        if isinstance(geom, (tuple, list)) and len(geom) == 4:
            x, y, w, h = geom
            return [int(x), int(y), int(x + w), int(y + h)]
        if hasattr(geom, "x") and hasattr(geom, "width"):
            x, y, w, h = geom.x(), geom.y(), geom.width(), geom.height()
            return [int(x), int(y), int(x + w), int(y + h)]
    except Exception:
        return None
    return None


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
        try:
            pt = parm.tuple()
            if pt is not None:
                tuple_l = str(pt.name()).lower()
        except Exception:
            pass

        is_focused = bool(
            focus_parms_lower
            and (pname_l in focus_parms_lower or tuple_l in focus_parms_lower or label_l in focus_parms_lower)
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
    for parm in chosen:
        pname = str(parm.name())
        folders, all_expanded, _ = inspect_parm_folders(parm)
        result[pname] = {
            "value": _safe_parm_eval(parm),
            "label": _safe_parm_label(parm),
            "is_default": _safe_parm_is_default(parm),
            "folders": folders,
            "all_folders_expanded": all_expanded,
        }
    return result


def _resolve_target_network(hou: Any, selected: list[Any], focus_base_types: set[str]) -> Any:
    """Pick target network: selected node's parent > first non-empty geo under /obj > /obj."""
    if selected:
        parent = selected[0].parent()
        if parent is not None:
            return parent

    obj = hou.node("/obj")
    if obj is not None:
        non_empty_geos: list[Any] = []
        try:
            for child in obj.children():
                if normalize_base_type(child.type().name()) == "geo":
                    try:
                        if len(child.children()) > 0:
                            non_empty_geos.append(child)
                    except Exception:
                        pass
        except Exception:
            pass

        if non_empty_geos:
            if focus_base_types:
                for geo in non_empty_geos:
                    try:
                        if any(normalize_base_type(c.type().name()) in focus_base_types for c in geo.children()):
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

    return {
        "ok": True,
        "timestamp": time.time(),
        "software": "houdini",
        "version": version,
        "network_path": network_path,
        "network_category": network_category,
        "selected_nodes": selected_summary,
        "nodes": nodes_out,
        "connections": connections_out,
        "parm_pane_rect": _get_parm_pane_rect(hou),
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
            if normalize_base_type(node.type().name()) == target_base:
                return node
        target_net = _resolve_target_network(hou, selected, {target_base})
        if target_net is not None:
            try:
                for child in target_net.children():
                    if normalize_base_type(child.type().name()) == target_base:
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
                    if normalize_base_type(sub.type().name()) == target_base:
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

    return {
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
        "parm_pane_rect": _get_parm_pane_rect(hou),
    }


def _build_handler_class(
    health_fn: Callable[[], dict[str, Any]] | None = None,
    snapshot_fn: Callable[[list[str] | None, list[str] | None, int], dict[str, Any]] | None = None,
    parm_state_fn: Callable[[str, str, str], dict[str, Any]] | None = None,
) -> type[BaseHTTPRequestHandler]:
    """Create a strict read-only HTTP request handler class."""

    _health = health_fn or (lambda: _run_in_hou_thread(_collect_health_impl))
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
            if path in ("/health", "/snapshot", "/parm_folder_state"):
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
            if path not in ("/snapshot", "/parm_folder_state"):
                self._reject_disallowed()
                return

            payload, err = self._read_json_body()
            if err is not None or payload is None:
                self._send_json(400, {"ok": False, "error": err or "bad request"})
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
    _snapshot_fn: Callable[[list[str] | None, list[str] | None, int], dict[str, Any]] | None = None,
    _parm_state_fn: Callable[[str, str, str], dict[str, Any]] | None = None,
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
            snapshot_fn=_snapshot_fn,
            parm_state_fn=_parm_state_fn,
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
