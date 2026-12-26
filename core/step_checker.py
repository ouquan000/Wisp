"""Pure-local, zero-latency, deterministic step checker for Wisp private tutor mode.

Compares before/after read-only DCC scene snapshots (e.g. Houdini read-only bridge)
against a GuideStep's structured `expected_state`, distinguishing required invariants
from freely adjustable creative parameters, and building a strictly sanitized minimal
diff payload safe to send to an optional AI explainer.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
import re
from typing import Any

from core.models import GuideStep

VALID_CHECK_STATUSES = (
    "matched",
    "reasonable_deviation",
    "wrong_connection",
    "missing_param",
    "disconnected",
    "warning_or_error",
    "inconclusive",
)

_VERSION_SUFFIX_RE = re.compile(r"::\d+(?:\.\d+)*$")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"'<>|,;)]+")
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|,;)]+")
_UNIX_OR_NODE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:obj|out|stage|mat|ch|img|shop|tasks|rop|vex|Users|home|etc|var|tmp|mnt|opt|Volumes)/[^\s\"'<>|,;)]+"
)
_SECRET_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_\-]{8,}|Bearer\s+\S+|(?:api[_-]?key|token|secret|password)\s*[:=]\s*\S+)",
    re.IGNORECASE,
)
_CODE_LINE_RE = re.compile(
    r"(?:\bimport\s+\w+|\bdef\s+\w+\s*\(|\bhou\.|@P\b|\bvector\s+\w+\s*=|\bfloat\s+\w+\s*=|\bint\s+\w+\s*=)",
    re.MULTILINE,
)


@dataclass
class StepCheckResult:
    status: str
    headline: str
    passed_items: list[str] = field(default_factory=list)
    issues: list[dict[str, Any]] = field(default_factory=list)
    local_explanation: str = ""
    minimal_diff_payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in VALID_CHECK_STATUSES:
            self.status = "inconclusive"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_node_type(raw: str) -> str:
    """Normalize DCC node type: strip category prefix, version suffix (e.g. ::3.0), and lowercase."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if "/" in text:
        text = text.rsplit("/", 1)[-1].strip()
    text = _VERSION_SUFFIX_RE.sub("", text).strip()
    return text.lower()


_NODE_TYPE_ALIAS_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"xform", "transform"}),
    frozenset({"geo", "geometry"}),
    frozenset({"attribwrangle", "attributewrangle", "attribute wrangle"}),
    frozenset({"copytopoints", "copy to points"}),
    frozenset({"polybevel", "poly bevel"}),
    frozenset({"cam", "camera"}),
    frozenset({"hlight", "light"}),
)


def _build_node_type_canonical_map() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for group in _NODE_TYPE_ALIAS_GROUPS:
        canonical = sorted(group, key=lambda s: (len(s), s))[0]
        for alias in group:
            mapping[alias] = canonical
            compact = alias.replace(" ", "").replace("_", "")
            mapping[compact] = canonical
    return mapping


_NODE_TYPE_CANONICAL = _build_node_type_canonical_map()

_PARM_ALIASES_BY_NODE: dict[str, dict[str, tuple[str, ...]]] = {
    "xform": {
        "scale_vec": ("s",),
        "scale_uniform": ("scale",),
        "uniformscale": ("scale",),
        "uniform scale": ("scale",),
        "scale": ("s",),
        "scale x": ("sx",),
        "scale y": ("sy",),
        "scale z": ("sz",),
        "translate": ("t",),
        "translate x": ("tx",),
        "translate y": ("ty",),
        "translate z": ("tz",),
        "rotate": ("r",),
        "rotate x": ("rx",),
        "rotate y": ("ry",),
        "rotate z": ("rz",),
    },
    "sphere": {
        "columns": ("cols",),
        "cols": ("columns",),
        "primitive type": ("type",),
        "primtype": ("type",),
        "radius": ("rad",),
        "uniformscale": ("scale",),
        "uniform scale": ("scale",),
    },
    "color": {
        "color": ("color",),
        "color type": ("colortype",),
        "class": ("class",),
    },
}
_GLOBAL_PARM_ALIASES: dict[str, tuple[str, ...]] = {
    "translate": ("t",),
    "translate x": ("tx",),
    "translate y": ("ty",),
    "translate z": ("tz",),
    "rotate": ("r",),
    "rotate x": ("rx",),
    "rotate y": ("ry",),
    "rotate z": ("rz",),
    "scale": ("s",),
    "scale x": ("sx",),
    "scale y": ("sy",),
    "scale z": ("sz",),
    "uniformscale": ("scale",),
    "uniform scale": ("scale",),
    "radius": ("rad",),
    "columns": ("cols",),
}
_TUPLE_SUFFIX_GROUPS: tuple[tuple[str, ...], ...] = (
    ("x", "y", "z", "w"),
    ("r", "g", "b", "a"),
    ("1", "2", "3", "4"),
)
_BRIDGE_NOT_CONNECTED_HINTS: tuple[str, ...] = (
    "connection refused",
    "unreachable",
    "not connected",
    "not running",
    "winerror 10061",
    "econnrefused",
    "failed to spawn",
    "not available",
    "未连接",
    "未启动",
)


def _canonical_node_type(norm: str) -> str:
    if not norm:
        return ""
    if norm in _NODE_TYPE_CANONICAL:
        return _NODE_TYPE_CANONICAL[norm]
    compact = norm.replace(" ", "").replace("_", "")
    if compact in _NODE_TYPE_CANONICAL:
        return _NODE_TYPE_CANONICAL[compact]
    return norm


def _node_type_matches(actual: str, expected: str, actual_type_label: str = "") -> bool:
    norm_a = normalize_node_type(actual)
    norm_e = normalize_node_type(expected)
    if not norm_e:
        return False

    def _pair_matches(cand: str, exp: str) -> bool:
        if not cand:
            return False
        if cand == exp:
            return True
        if "::" in cand and "::" not in exp:
            if cand.split("::")[-1] == exp:
                return True
            cand = cand.split("::")[-1]
        elif "::" in exp and "::" not in cand:
            if exp.split("::")[-1] == cand:
                return True
            exp = exp.split("::")[-1]
        if _canonical_node_type(cand) == _canonical_node_type(exp):
            return True
        if cand.replace(" ", "").replace("_", "") == exp.replace(" ", "").replace("_", ""):
            return True
        return False

    if _pair_matches(norm_a, norm_e):
        return True
    if actual_type_label:
        norm_lbl = normalize_node_type(actual_type_label)
        if _pair_matches(norm_lbl, norm_e):
            return True
    return False


def _node_matches_type(node: dict[str, Any], expected: str) -> bool:
    return _node_type_matches(
        str(node.get("raw_type") or ""),
        expected,
        str(node.get("type_label") or ""),
    )


def _sanitize_text(value: Any, max_len: int = 160) -> str:
    """Strip file paths, node hierarchy paths, secrets, and code snippets from strings."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    text = _SECRET_RE.sub("<redacted>", text)
    text = _WIN_PATH_RE.sub("<path>", text)
    text = _UNC_PATH_RE.sub("<path>", text)
    text = _UNIX_OR_NODE_PATH_RE.sub("<node_path>", text)
    # Strip multiline code snippets (VEX/Python) rather than leaking source code
    if "\n" in text or _CODE_LINE_RE.search(text):
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if len(lines) > 1 or _CODE_LINE_RE.search(text):
            return "<omitted_expression_or_code>"
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _sanitize_value(value: Any) -> Any:
    """Sanitize primitive/list/dict values for safe inclusion in minimal_diff_payload."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _sanitize_text(value, max_len=120)
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(v) for v in value[:8]]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = str(k)
            if key.lower() in {"path", "node_path", "hip_file", "file_path", "code", "snippet", "vex", "script"}:
                continue
            out[key] = _sanitize_value(v)
        return out
    return _sanitize_text(value, max_len=80)


def _to_float(val: Any) -> float | None:
    if isinstance(val, bool):
        return float(int(val))
    if isinstance(val, (int, float)):
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            f = float(s)
            return None if (math.isnan(f) or math.isinf(f)) else f
        except ValueError:
            return None
    return None


def _to_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return abs(float(val)) > 1e-9
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("", "0", "0.0", "false", "no", "off", "none", "null"):
            return False
        return True
    if isinstance(val, (list, tuple, dict)):
        return any(_to_bool(x) for x in (val.values() if isinstance(val, dict) else val))
    return bool(val)


def _extract_node_params(node: dict[str, Any]) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Normalize a node's parameters into (values_by_key, metadata_by_key)."""
    raw_params = node.get("params")
    if raw_params is None:
        raw_params = node.get("parms")
    values: dict[str, Any] = {}
    meta: dict[str, dict[str, Any]] = {}

    if isinstance(raw_params, dict):
        for k, v in raw_params.items():
            key = str(k).strip()
            if not key:
                continue
            if isinstance(v, dict) and "value" in v:
                values[key] = v.get("value")
                meta[key] = v
            else:
                values[key] = v
                meta[key] = {}
    elif isinstance(raw_params, list):
        for item in raw_params:
            if not isinstance(item, dict):
                continue
            key = str(item.get("name") or item.get("parm") or "").strip()
            if not key:
                continue
            values[key] = item.get("value")
            meta[key] = item
            label = str(item.get("label") or "").strip()
            if label and label not in values:
                values[label] = item.get("value")
                meta[label] = item
    return values, meta


def _try_aggregate_tuple(
    values: dict[str, Any],
    meta: dict[str, dict[str, Any]],
    lower_map: dict[str, str],
    base_name: str,
) -> tuple[bool, Any, dict[str, Any]]:
    """Resolve a multi-component ParmTuple from either an explicit tuple entry or scalar components."""
    base_low = (base_name or "").strip().lower()
    if not base_low:
        return False, None, {}

    if base_low in lower_map:
        real_k = lower_map[base_low]
        val = values[real_k]
        m = meta.get(real_k, {})
        if m.get("is_tuple") is True or isinstance(val, (list, tuple)):
            return True, list(val) if isinstance(val, tuple) else val, m

    # Aggregate by explicit `tuple_name` metadata emitted by the bridge
    by_tuple_name = [
        k
        for k, m in meta.items()
        if isinstance(m, dict)
        and str(m.get("tuple_name") or "").strip().lower() == base_low
        and not m.get("is_tuple")
        and k in values
    ]
    if len(by_tuple_name) >= 2:
        combined_meta = {
            "is_tuple": True,
            "components": by_tuple_name,
            "is_default": all(bool(meta.get(k, {}).get("is_default", True)) for k in by_tuple_name),
            "label": str(meta.get(by_tuple_name[0], {}).get("label", "")),
        }
        return True, [values[k] for k in by_tuple_name], combined_meta

    # Legacy snapshots: aggregate scalar components by standard Houdini suffixes (x/y/z, r/g/b, 1/2/3)
    for group in _TUPLE_SUFFIX_GROUPS:
        matched_keys = [lower_map[f"{base_low}{suf}"] for suf in group if f"{base_low}{suf}" in lower_map]
        if len(matched_keys) >= 2 or (len(matched_keys) == 1 and base_low not in lower_map):
            combined_meta = {
                "is_tuple": True,
                "components": matched_keys,
                "is_default": all(bool(meta.get(k, {}).get("is_default", True)) for k in matched_keys),
                "label": str(meta.get(matched_keys[0], {}).get("label", "")),
            }
            return True, [values[k] for k in matched_keys], combined_meta

    return False, None, {}


def _lookup_param(
    values: dict[str, Any],
    meta: dict[str, dict[str, Any]],
    parm_name: str,
    label: str = "",
    expected: Any = None,
    node_type: str = "",
) -> tuple[bool, Any, dict[str, Any]]:
    """Lookup parameter with tuple aggregation, Scale vs Uniform Scale disambiguation, and aliases."""
    lower_map = {k.lower(): k for k in values}
    pname_low = (parm_name or "").strip().lower()
    label_low = (label or "").strip().lower()
    expects_vector = isinstance(expected, (list, tuple))
    canon_nt = _canonical_node_type(normalize_node_type(node_type))

    def _alias_candidates(key_low: str) -> list[str]:
        out: list[str] = []
        if canon_nt in _PARM_ALIASES_BY_NODE:
            for a in _PARM_ALIASES_BY_NODE[canon_nt].get(key_low, ()):
                if a not in out:
                    out.append(a)
        for a in _GLOBAL_PARM_ALIASES.get(key_low, ()):
            if a not in out:
                out.append(a)
        return out

    # 1. Disambiguate 3-axis Scale ('s') vs scalar Uniform Scale ('scale')
    if pname_low in ("scale", "s", "scale_vec") and (expects_vector or label_low == "scale"):
        if pname_low == "s" or pname_low == "scale_vec":
            ok_s, val_s, meta_s = _try_aggregate_tuple(values, meta, lower_map, "s")
            if ok_s:
                return True, val_s, meta_s
        else:
            # Caller passed parm='scale' with vector expected or label='Scale'
            direct_k = lower_map.get("scale")
            direct_is_scalar_uniform = (
                direct_k is not None
                and not isinstance(values[direct_k], (list, tuple))
                and not meta.get(direct_k, {}).get("is_tuple")
                and (
                    expects_vector
                    or str(meta.get(direct_k, {}).get("label") or "").strip().lower() == "uniform scale"
                )
            )
            if direct_k is None or direct_is_scalar_uniform:
                ok_s, val_s, meta_s = _try_aggregate_tuple(values, meta, lower_map, "s")
                if ok_s:
                    return True, val_s, meta_s

    # 2. When expecting a vector/tuple, prefer tuple resolution on parm_name and its aliases
    if expects_vector:
        ok_t, val_t, meta_t = _try_aggregate_tuple(values, meta, lower_map, parm_name)
        if ok_t:
            return True, val_t, meta_t
        for alias in _alias_candidates(pname_low):
            ok_a, val_a, meta_a = _try_aggregate_tuple(values, meta, lower_map, alias)
            if ok_a:
                return True, val_a, meta_a

    # 3. Direct exact / case-insensitive lookup on parm_name
    if parm_name and parm_name in values:
        return True, values[parm_name], meta.get(parm_name, {})
    if pname_low and pname_low in lower_map:
        real_k = lower_map[pname_low]
        return True, values[real_k], meta.get(real_k, {})

    # 4. Multi-component ParmTuple aggregation on parm_name (e.g. 'color' -> colorr/colorg/colorb)
    ok_t, val_t, meta_t = _try_aggregate_tuple(values, meta, lower_map, parm_name)
    if ok_t:
        return True, val_t, meta_t

    # 5. Alias lookup (node-specific then global)
    for alias in _alias_candidates(pname_low):
        ok_a, val_a, meta_a = _try_aggregate_tuple(values, meta, lower_map, alias)
        if ok_a:
            return True, val_a, meta_a
        if alias in lower_map:
            real_k = lower_map[alias]
            return True, values[real_k], meta.get(real_k, {})

    # 6. Direct lookup by label in values
    if label and label in values:
        return True, values[label], meta.get(label, {})
    if label_low and label_low in lower_map:
        real_k = lower_map[label_low]
        return True, values[real_k], meta.get(real_k, {})

    # 7. Fallback: match against metadata's `label` field (preferring tuple / aggregating siblings)
    if label_low:
        matching_keys = [
            k
            for k, m in meta.items()
            if isinstance(m, dict) and str(m.get("label", "")).strip().lower() == label_low and k in values
        ]
        if matching_keys:
            for k in matching_keys:
                if meta.get(k, {}).get("is_tuple") is True or isinstance(values[k], (list, tuple)):
                    return True, values[k], meta.get(k, {})
            if len(matching_keys) >= 2:
                combined_meta = {
                    "is_tuple": True,
                    "components": matching_keys,
                    "is_default": all(bool(meta.get(k, {}).get("is_default", True)) for k in matching_keys),
                    "label": str(meta.get(matching_keys[0], {}).get("label", "")),
                }
                return True, [values[k] for k in matching_keys], combined_meta
            k0 = matching_keys[0]
            tname0 = str(meta.get(k0, {}).get("tuple_name") or "").strip()
            if tname0 and tname0.lower() != k0.lower() and pname_low != k0.lower():
                ok_t0, val_t0, meta_t0 = _try_aggregate_tuple(values, meta, lower_map, tname0)
                if ok_t0:
                    return True, val_t0, meta_t0
            return True, values[k0], meta.get(k0, {})

    return False, None, {}


def _extract_nodes(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract unified list of normalized node records from a snapshot."""
    raw_list: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    def _add_node(n: Any) -> None:
        if not isinstance(n, dict):
            return
        name = str(n.get("name") or "").strip()
        path = str(n.get("path") or "").strip()
        ntype = str(n.get("type") or n.get("type_name") or n.get("node_type") or "").strip()
        if not ntype and not name:
            return
        dedup_key = path or f"{name}::{ntype}"
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        raw_list.append(n)

    for bucket in ("nodes", "network_nodes", "context_nodes", "selected_nodes"):
        items = snapshot.get(bucket)
        if isinstance(items, list):
            for item in items:
                _add_node(item)

    disp = snapshot.get("display_node")
    if isinstance(disp, dict):
        _add_node(disp)

    normalized: list[dict[str, Any]] = []
    for n in raw_list:
        ntype = str(n.get("type") or n.get("type_name") or n.get("node_type") or "").strip()
        type_label = str(n.get("type_label") or "").strip()
        name = str(n.get("name") or "").strip()
        values, meta = _extract_node_params(n)
        errors = [str(e).strip() for e in (n.get("errors") or []) if str(e).strip()]
        warnings = [str(w).strip() for w in (n.get("warnings") or []) if str(w).strip()]
        is_display = bool(n.get("is_display") or n.get("display_flag"))
        is_bypassed = bool(n.get("is_bypassed") or n.get("bypass_flag") or n.get("bypassed") or n.get("bypass"))
        normalized.append(
            {
                "name": name,
                "raw_type": ntype,
                "norm_type": normalize_node_type(ntype),
                "type_label": type_label,
                "is_display": is_display,
                "is_bypassed": is_bypassed,
                "errors": errors,
                "warnings": warnings,
                "inputs_raw": n.get("inputs") or [],
                "params": values,
                "param_meta": meta,
            }
        )
    return normalized


def _extract_connections(snapshot: dict[str, Any], nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract normalized directed connections from top-level connections and per-node inputs."""
    node_type_by_name = {n["name"]: n["raw_type"] for n in nodes if n["name"]}
    conns: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str, int]] = set()

    def _add(from_name: str, from_type: str, from_output: int, to_name: str, to_type: str, to_input: int) -> None:
        ft = from_type or node_type_by_name.get(from_name, "")
        tt = to_type or node_type_by_name.get(to_name, "")
        sig = (from_name or normalize_node_type(ft), int(from_output), to_name or normalize_node_type(tt), int(to_input))
        if sig in seen:
            return
        seen.add(sig)
        conns.append(
            {
                "from_name": from_name,
                "from_type": ft,
                "from_norm_type": normalize_node_type(ft),
                "from_output": int(from_output),
                "to_name": to_name,
                "to_type": tt,
                "to_norm_type": normalize_node_type(tt),
                "to_input": int(to_input),
            }
        )

    # 1. Per-node inputs list
    for node in nodes:
        raw_inputs = node.get("inputs_raw") or []
        if not isinstance(raw_inputs, list):
            continue
        for idx, inp in enumerate(raw_inputs):
            if inp is None:
                continue
            if isinstance(inp, dict):
                to_in = inp.get("input_index")
                if to_in is None:
                    to_in = inp.get("to_input")
                if to_in is None:
                    to_in = inp.get("index", idx)
                from_out = inp.get("from_output")
                if from_out is None:
                    from_out = inp.get("output_index", 0)
                from_name = str(inp.get("from_name") or inp.get("node") or inp.get("name") or "").strip()
                from_type = str(
                    inp.get("from_type") or inp.get("node_type") or inp.get("type") or inp.get("type_name") or ""
                ).strip()
                if not from_name and not from_type:
                    continue
                _add(from_name, from_type, int(from_out or 0), node["name"], node["raw_type"], int(to_in or 0))
            elif isinstance(inp, str) and inp.strip():
                from_name = inp.strip()
                _add(from_name, node_type_by_name.get(from_name, ""), 0, node["name"], node["raw_type"], idx)

    # 2. Top-level connections list
    raw_conns = snapshot.get("connections")
    if isinstance(raw_conns, list):
        for c in raw_conns:
            if not isinstance(c, dict):
                continue
            from_name = str(c.get("from_name") or c.get("from_node") or "").strip()
            from_type = str(c.get("from_type") or c.get("from_node_type") or "").strip()
            to_name = str(c.get("to_name") or c.get("to_node") or "").strip()
            to_type = str(c.get("to_type") or c.get("to_node_type") or "").strip()
            from_out = int(c.get("from_output", c.get("output_index", 0)) or 0)
            to_in = int(c.get("to_input", c.get("input_index", 0)) or 0)
            if not (from_name or from_type) or not (to_name or to_type):
                continue
            _add(from_name, from_type, from_out, to_name, to_type, to_in)

    return conns


def _extract_display_node_types(snapshot: dict[str, Any], nodes: list[dict[str, Any]]) -> list[str]:
    found: list[str] = []
    for n in nodes:
        if n["is_display"] and n["raw_type"]:
            found.append(n["raw_type"])
    disp = snapshot.get("display_node")
    if isinstance(disp, dict):
        dt = str(disp.get("type") or disp.get("type_name") or disp.get("node_type") or "").strip()
        if dt and dt not in found:
            found.append(dt)
    elif isinstance(disp, str) and disp.strip():
        # Could be a node name or node type
        matched = next((n["raw_type"] for n in nodes if n["name"] == disp.strip()), disp.strip())
        if matched and matched not in found:
            found.append(matched)
    return found


def extract_focus_hints(step: GuideStep) -> tuple[list[str], list[str]]:
    """Extract (focus_node_types, focus_parms) from step.expected_state for read-only bridge queries."""
    exp = step.expected_state if isinstance(step.expected_state, dict) else {}
    req = exp.get("required") if isinstance(exp.get("required"), dict) else {}
    adj = exp.get("adjustable") if isinstance(exp.get("adjustable"), list) else []
    alts = exp.get("alternatives") if isinstance(exp.get("alternatives"), list) else []
    chk = exp.get("check_target_parm") if isinstance(exp.get("check_target_parm"), dict) else {}

    node_types: list[str] = []
    parms: list[str] = []

    def _add_nt(val: Any) -> None:
        s = str(val or "").strip()
        if s and s not in node_types:
            node_types.append(s)

    def _add_p(val: Any) -> None:
        s = str(val or "").strip()
        if s and s not in parms:
            parms.append(s)

    for nt in req.get("node_types") or []:
        _add_nt(nt)
    for c in req.get("connections") or []:
        if isinstance(c, dict):
            _add_nt(c.get("from_type"))
            _add_nt(c.get("to_type"))
    _add_nt(req.get("display_node_type"))
    for p in req.get("params") or []:
        if isinstance(p, dict):
            _add_nt(p.get("node_type"))
            _add_p(p.get("parm"))
    for a in adj:
        if isinstance(a, dict):
            _add_nt(a.get("node_type"))
            _add_p(a.get("parm"))
    for alt in alts:
        if isinstance(alt, dict):
            for nt in alt.get("node_types") or []:
                _add_nt(nt)
    _add_nt(chk.get("node_type"))
    _add_p(chk.get("parm"))
    return node_types, parms


def _has_verifiable_expectations(expected_state: dict[str, Any]) -> bool:
    if not isinstance(expected_state, dict) or not expected_state:
        return False
    req = expected_state.get("required")
    if isinstance(req, dict):
        if (
            req.get("node_types")
            or req.get("connections")
            or req.get("display_node_type")
            or req.get("params")
            or req.get("network_path")
            or req.get("network_path_contains")
            or req.get("pwd_contains")
        ):
            return True
    adj = expected_state.get("adjustable")
    if isinstance(adj, list) and len(adj) > 0:
        return True
    return False


def _path_segments(raw_path: str) -> list[str]:
    return [seg.strip().lower() for seg in str(raw_path or "").strip().split("/") if seg.strip()]


def _network_path_matches(actual_path: str, expected_path: str, *, exact: bool = False) -> bool:
    """Segment-aware Houdini network path matching (prevents partial substring collisions)."""
    act_segs = _path_segments(actual_path)
    exp_segs = _path_segments(expected_path)
    if not act_segs or not exp_segs:
        return False
    if exact:
        return act_segs == exp_segs
    # Check contiguous segment subsequence or prefix-segment match (e.g. 'sphere_object1' or 'sphere')
    n_exp = len(exp_segs)
    for i in range(len(act_segs) - n_exp + 1):
        window = act_segs[i : i + n_exp]
        if window == exp_segs:
            return True
    # Also allow matching container prefix like expected='sphere_object' against 'sphere_object1'
    if n_exp == 1:
        exp_single = exp_segs[0]
        if any(seg == exp_single or seg.startswith(exp_single) for seg in act_segs):
            return True
    return False


def _format_val_compact(val: Any) -> str:
    if isinstance(val, (list, tuple)):
        parts = []
        for x in val:
            if isinstance(x, float):
                parts.append(f"{x:g}")
            else:
                parts.append(str(x))
        return "(" + ", ".join(parts) + ")"
    if isinstance(val, float):
        return f"{val:g}"
    return str(val)


def _build_concise_param_diff(label: str, actual: Any, expected: Any) -> str:
    if isinstance(actual, (list, tuple)) and isinstance(expected, (list, tuple)) and len(actual) == len(expected):
        axis_names = ("X", "Y", "Z", "W") if len(expected) <= 4 else tuple(str(i + 1) for i in range(len(expected)))
        diffs = []
        for idx, (av, ev) in enumerate(zip(actual, expected)):
            an, en = _to_float(av), _to_float(ev)
            if an is not None and en is not None:
                if abs(an - en) > 1e-4:
                    diffs.append(f"{label} {axis_names[idx]}：当前 {an:g} → 目标 {en:g}")
            elif str(av).strip().lower() != str(ev).strip().lower():
                diffs.append(f"{label} {axis_names[idx]}：当前 {av} → 目标 {ev}")
        if diffs:
            return "；".join(diffs[:2])
    if actual is None:
        return f"{label}：未读取到，目标 {_format_val_compact(expected)}"
    return f"{label}：当前 {_format_val_compact(actual)} → 目标 {_format_val_compact(expected)}"


def _evaluate_param_op(
    op: str,
    actual: Any,
    expected: Any,
    tolerance: float | None,
    before_found: bool,
    before_val: Any,
    parm_meta: dict[str, Any],
) -> tuple[bool | None, str]:
    """Evaluate a required parameter operator.

    Returns (passed_or_none_if_inconclusive, detail_reason).
    """
    norm_op = (op or "eq").strip().lower()
    if norm_op in ("equals", "==", "equal"):
        norm_op = "eq"

    if norm_op == "truthy":
        ok = _to_bool(actual)
        return ok, "" if ok else f"预期开启/非空，当前为 {actual!r}"

    if norm_op == "nonzero":
        if isinstance(actual, (list, tuple)):
            nums = [_to_float(x) for x in actual]
            ok = any(x is not None and abs(x) > 1e-9 for x in nums)
            return ok, "" if ok else f"预期非零，当前为 {actual!r}"
        num = _to_float(actual)
        if num is not None:
            ok = abs(num) > 1e-9
            return ok, "" if ok else f"预期非零，当前为 {actual}"
        ok = _to_bool(actual)
        return ok, "" if ok else f"预期非零，当前为 {actual!r}"

    if norm_op == "changed":
        if before_found:
            if isinstance(before_val, (list, tuple)) and isinstance(actual, (list, tuple)):
                if len(before_val) != len(actual):
                    return True, ""
                changed = False
                for bv, av in zip(before_val, actual):
                    bn, an = _to_float(bv), _to_float(av)
                    if bn is not None and an is not None:
                        if abs(an - bn) > 1e-9:
                            changed = True
                            break
                    elif str(av).strip() != str(bv).strip():
                        changed = True
                        break
                return changed, "" if changed else f"参数未发生变化（仍为 {actual!r}）"
            b_num, a_num = _to_float(before_val), _to_float(actual)
            if b_num is not None and a_num is not None:
                ok = abs(a_num - b_num) > 1e-9
            else:
                ok = str(actual).strip() != str(before_val).strip()
            return ok, "" if ok else f"参数未发生变化（仍为 {actual!r}）"
        if "is_default" in parm_meta:
            ok = not bool(parm_meta.get("is_default"))
            return ok, "" if ok else f"参数仍为默认值（{actual!r}）"
        return None, "缺少步骤前快照，无法确认该参数是否发生变化"

    # Component-wise comparison when expected is a list/tuple (e.g. Scale [1, 0.3, 1], Color [0, 0.175, 1])
    if isinstance(expected, (list, tuple)) and norm_op in ("eq", "approx"):
        if not isinstance(actual, (list, tuple)):
            return False, f"预期向量 {list(expected)!r}，当前为 {actual!r}"
        if len(actual) != len(expected):
            return False, f"预期 {len(expected)} 维参数 {list(expected)!r}，当前为 {list(actual)!r}"
        for idx, (a_item, e_item) in enumerate(zip(actual, expected)):
            ai_num = _to_float(a_item)
            ei_num = _to_float(e_item)
            if ai_num is not None and ei_num is not None:
                if norm_op == "approx":
                    tol = float(tolerance) if tolerance is not None else max(1e-4, abs(ei_num) * 0.05)
                else:
                    tol = float(tolerance) if tolerance is not None else 1e-6
                if abs(ai_num - ei_num) > tol:
                    return False, f"预期 {list(expected)!r}，当前为 {list(actual)!r}（第 {idx + 1} 分量不匹配）"
            else:
                if str(a_item).strip().lower() != str(e_item).strip().lower():
                    return False, f"预期 {list(expected)!r}，当前为 {list(actual)!r}（第 {idx + 1} 分量不匹配）"
        return True, ""

    a_num = _to_float(actual)
    e_num = _to_float(expected)

    if norm_op == "approx":
        if a_num is None or e_num is None:
            ok = str(actual).strip().lower() == str(expected).strip().lower()
            return ok, "" if ok else f"预期接近 {expected!r}，当前为 {actual!r}"
        tol = float(tolerance) if tolerance is not None else max(1e-4, abs(e_num) * 0.05)
        ok = abs(a_num - e_num) <= tol
        return ok, "" if ok else f"预期约 {expected}（±{tol:g}），当前为 {actual}"

    if norm_op in ("gt", "ge", "lt", "le"):
        if a_num is None or e_num is None:
            return False, f"当前值 {actual!r} 不是可比较的数值"
        if norm_op == "gt":
            ok = a_num > e_num
            sym = ">"
        elif norm_op == "ge":
            ok = a_num >= e_num
            sym = ">="
        elif norm_op == "lt":
            ok = a_num < e_num
            sym = "<"
        else:
            ok = a_num <= e_num
            sym = "<="
        return ok, "" if ok else f"预期 {sym} {expected}，当前为 {actual}"

    # Default: "eq"
    if isinstance(expected, bool):
        ok = _to_bool(actual) is expected
        return ok, "" if ok else f"预期 {expected}，当前为 {actual!r}"
    if isinstance(expected, str):
        exp_low = expected.strip().lower()
        if str(actual).strip().lower() == exp_low:
            return True, ""
        menu_token = str(parm_meta.get("menu_token") or "").strip()
        menu_label = str(parm_meta.get("menu_label") or "").strip()
        if menu_token and menu_token.lower() == exp_low:
            return True, ""
        if menu_label and menu_label.lower() == exp_low:
            return True, ""
        if a_num is not None and e_num is not None:
            tol = float(tolerance) if tolerance is not None else 1e-6
            if abs(a_num - e_num) <= tol:
                return True, ""
        if menu_token or menu_label:
            menu_desc = " / ".join(x for x in (menu_token, menu_label) if x)
            return False, f"预期 {expected!r}，当前为 {actual!r}（{menu_desc}）"
        return False, f"预期 {expected!r}，当前为 {actual!r}"
    if a_num is not None and e_num is not None:
        tol = float(tolerance) if tolerance is not None else 1e-6
        ok = abs(a_num - e_num) <= tol
        return ok, "" if ok else f"预期 {expected}，当前为 {actual}"
    ok = str(actual).strip().lower() == str(expected).strip().lower()
    return ok, "" if ok else f"预期 {expected!r}，当前为 {actual!r}"


def _build_minimal_diff_payload(
    step: GuideStep,
    status: str,
    passed_items: list[str],
    issues: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build strictly minimal, sanitized diff payload with zero paths, code, or secrets."""
    sanitized_passed = [_sanitize_text(item, max_len=140) for item in passed_items[:12]]
    sanitized_issues = [_sanitize_value(issue) for issue in issues[:12]]
    return {
        "step_title": _sanitize_text(step.title, max_len=100),
        "goal": _sanitize_text(step.goal or step.instruction, max_len=160),
        "principle": _sanitize_text(step.principle or step.reason, max_len=180),
        "status": status,
        "passed_items": sanitized_passed,
        "issues": sanitized_issues,
    }


def _build_local_explanation(
    step: GuideStep,
    status: str,
    passed_items: list[str],
    issues: list[dict[str, Any]],
) -> str:
    """Build clear, jargon-light Chinese explanation usable completely offline."""
    parts: list[str] = []

    if passed_items:
        parts.append("【已经做对的部分】" + "；".join(passed_items[:6]) + "。")

    err_issues = [i for i in issues if i.get("severity") != "info"]
    info_issues = [i for i in issues if i.get("severity") == "info"]

    if status == "matched":
        parts.append("【检查结果】这一步的必要条件全部通过，可以直接进入下一步。")
        if step.principle:
            parts.append(f"【原理小结】{step.principle}")
        return "\n".join(parts)

    if status == "reasonable_deviation":
        dev_notes = [str(i.get("message", "")) for i in info_issues if i.get("message")]
        if dev_notes:
            parts.append("【差异说明（不算错）】" + "；".join(dev_notes[:4]) + "。")
        parts.append(
            "【影响与建议】这一步的必要条件都已满足，可调节参数或合理替代节点与教程参考值不同完全不算错。"
            "如果视口里的造型/质感符合你的预期，可以放心继续下一步；如果想先贴近教程效果，再参考提示微调即可。"
        )
        return "\n".join(parts)

    if status == "warning_or_error":
        msgs = [str(i.get("message", "")) for i in err_issues if i.get("category") == "warning_or_error"]
        parts.append("【发现报错或警告】" + "；".join(msgs[:4]) + "。")
        parts.append("【影响与建议】节点报错或警告通常会导致下游无法正常计算，建议先核对上游输入和必填参数后再重新检查。")
        return "\n".join(parts)

    if status == "wrong_connection":
        msgs = [str(i.get("message", "")) for i in err_issues if i.get("category") == "wrong_connection"]
        parts.append("【连线接错位置】" + "；".join(msgs[:4]) + "。")
        parts.append("【影响与建议】接错源节点或插错输入端口会让下游拿到错误数据，请按提示把连线改接到正确的输入口后再点检查。")
        return "\n".join(parts)

    if status == "disconnected":
        msgs = [str(i.get("message", "")) for i in err_issues if i.get("category") in ("disconnected", "missing_node")]
        parts.append("【节点未接通】" + "；".join(msgs[:4]) + "。")
        parts.append("【影响与建议】上下游还没连起来时，后面的节点拿不到几何/属性数据，请把对应端口连上后再点检查。")
        return "\n".join(parts)

    if status == "missing_param":
        msgs = [str(i.get("message", "")) for i in err_issues]
        parts.append("【遗漏必要设置】" + "；".join(msgs[:4]) + "。")
        if step.principle:
            parts.append(f"【为什么重要】{step.principle}")
        parts.append("【怎么调】请在参数面板或节点旗标里补齐上面提到的必要项，再点击一次「检查这一步」。")
        return "\n".join(parts)

    # inconclusive
    msgs = [str(i.get("message", "")) for i in issues if i.get("message")]
    if msgs:
        parts.append("【无法判断原因】" + "；".join(msgs[:3]) + "。")
    parts.append("【建议】当前证据不足，本地不会强行判错；请对照教程画面与说明自行确认。")
    return "\n".join(parts)


def _classify_bridge_error(after_snapshot: dict[str, Any] | None) -> tuple[str, str]:
    """Classify unavailable snapshot into ('not_connected' | 'read_failed', sanitized_err)."""
    if not isinstance(after_snapshot, dict):
        return "not_connected", ""
    explicit_kind = str(after_snapshot.get("error_kind") or "").strip().lower()
    raw_err = _sanitize_text(after_snapshot.get("error") or after_snapshot.get("message") or "", max_len=120)
    if explicit_kind in ("not_connected", "read_failed"):
        return explicit_kind, raw_err
    if not raw_err:
        return "not_connected", ""
    low_err = raw_err.lower()
    if any(hint in low_err for hint in _BRIDGE_NOT_CONNECTED_HINTS):
        return "not_connected", raw_err
    return "read_failed", raw_err


def check_step(
    step: GuideStep,
    before_snapshot: dict[str, Any] | None,
    after_snapshot: dict[str, Any] | None,
) -> StepCheckResult:
    """Deterministically verify a GuideStep against before/after read-only scene snapshots."""
    # 0a. Check verifiable expectations FIRST so steps without structured expectations
    # never falsely blame bridge connectivity.
    expected_state = step.expected_state if isinstance(step.expected_state, dict) else {}
    if not _has_verifiable_expectations(expected_state):
        reason = "当前步骤没有可自动核验的结构化预期，仅作参考"
        issues = [{"category": "no_expected_state", "severity": "info", "message": reason}]
        return StepCheckResult(
            status="inconclusive",
            headline="无法自动判断：当前步骤缺少可核验条件",
            passed_items=[],
            issues=issues,
            local_explanation=_build_local_explanation(step, "inconclusive", [], issues),
            minimal_diff_payload=_build_minimal_diff_payload(step, "inconclusive", [], issues),
        )

    # 0b. Guard: snapshot unavailable, bridge disconnected, or bridge read failed
    if not isinstance(after_snapshot, dict) or not after_snapshot.get("ok"):
        error_kind, raw_err = _classify_bridge_error(after_snapshot)
        if error_kind == "read_failed":
            reason = (
                f"Houdini 只读桥读取当前场景失败（{raw_err}）"
                if raw_err
                else "Houdini 只读桥读取当前场景状态失败"
            )
            headline = "无法自动判断：读取 Houdini 场景状态失败"
        else:
            reason = (
                f"未连接到 Houdini 只读桥（{raw_err}）"
                if raw_err
                else "未连接到 Houdini 只读桥，无法读取当前场景状态"
            )
            headline = "无法自动判断：未获取到 Houdini 场景状态"
        issues = [
            {
                "category": "bridge_unavailable",
                "error_kind": error_kind,
                "severity": "info",
                "message": reason,
            }
        ]
        return StepCheckResult(
            status="inconclusive",
            headline=headline,
            passed_items=[],
            issues=issues,
            local_explanation=_build_local_explanation(step, "inconclusive", [], issues),
            minimal_diff_payload=_build_minimal_diff_payload(step, "inconclusive", [], issues),
        )

    after_nodes = _extract_nodes(after_snapshot)
    after_conns = _extract_connections(after_snapshot, after_nodes)
    before_nodes = (
        _extract_nodes(before_snapshot)
        if isinstance(before_snapshot, dict) and before_snapshot.get("ok")
        else []
    )

    required = expected_state.get("required") if isinstance(expected_state.get("required"), dict) else {}
    adjustable = expected_state.get("adjustable") if isinstance(expected_state.get("adjustable"), list) else []
    alternatives = expected_state.get("alternatives") if isinstance(expected_state.get("alternatives"), list) else []
    check_target = expected_state.get("check_target_parm") if isinstance(expected_state.get("check_target_parm"), dict) else {}

    req_node_types: list[str] = [str(x).strip() for x in (required.get("node_types") or []) if str(x).strip()]
    req_connections: list[dict[str, Any]] = [c for c in (required.get("connections") or []) if isinstance(c, dict)]
    req_display_type: str = str(required.get("display_node_type") or "").strip()
    req_params: list[dict[str, Any]] = [p for p in (required.get("params") or []) if isinstance(p, dict)]
    req_net_exact: str = str(required.get("network_path") or "").strip()
    req_net_contains: str = str(required.get("network_path_contains") or required.get("pwd_contains") or "").strip()

    # Collect all node types relevant to this step
    relevant_types: list[str] = list(req_node_types)
    for c in req_connections:
        for k in ("from_type", "to_type"):
            v = str(c.get(k) or "").strip()
            if v:
                relevant_types.append(v)
    if req_display_type:
        relevant_types.append(req_display_type)
    for p in req_params:
        v = str(p.get("node_type") or "").strip()
        if v:
            relevant_types.append(v)
    for a in adjustable:
        if isinstance(a, dict):
            v = str(a.get("node_type") or "").strip()
            if v:
                relevant_types.append(v)
    for alt in alternatives:
        if isinstance(alt, dict):
            for nt in (alt.get("node_types") or []):
                if str(nt).strip():
                    relevant_types.append(str(nt).strip())
    if check_target.get("node_type"):
        relevant_types.append(str(check_target["node_type"]).strip())

    passed_items: list[str] = []
    issues: list[dict[str, Any]] = []

    requires_scene_nodes = bool(
        req_node_types
        or req_connections
        or req_display_type
        or any(str(p.get("node_type") or "").strip() for p in req_params)
    )
    is_empty_scene = len(after_nodes) == 0 and requires_scene_nodes
    if is_empty_scene:
        issues.append(
            {
                "category": "empty_scene",
                "severity": "error",
                "expected_node_types": [normalize_node_type(t) for t in req_node_types],
                "message": "当前 Houdini 场景为空，尚未创建本步所需的节点",
            }
        )

    has_warning_or_error = False
    has_wrong_connection = False
    has_disconnected = False
    has_missing_param = False
    has_missing_node = False
    has_reasonable_deviation = False
    has_inconclusive_param = False

    # 0c. Check required network container path / pwd (e.g. entering /obj/sphere_object1)
    if req_net_exact or req_net_contains:
        actual_pwd = str(after_snapshot.get("network_editor_pwd") or after_snapshot.get("network_path") or "").strip()
        exp_net = req_net_exact or req_net_contains
        is_exact = bool(req_net_exact)
        if actual_pwd and _network_path_matches(actual_pwd, exp_net, exact=is_exact):
            passed_items.append(f"已进入目标层级（{exp_net}）")
        else:
            has_missing_param = True
            cur_disp = actual_pwd or "未知层级"
            issues.append(
                {
                    "category": "wrong_network_context",
                    "severity": "error",
                    "expected": exp_net,
                    "actual": cur_disp,
                    "concise_diff": f"当前层级：{cur_disp} → 目标应进入 {exp_net}",
                    "message": f"当前所在层级为 {cur_disp}，请先双击进入目标节点（{exp_net}）内部",
                }
            )

    # Helper: find active reasonable alternatives present in scene
    matched_alternatives: list[dict[str, Any]] = []
    for alt in alternatives:
        if not isinstance(alt, dict):
            continue
        alt_types = [str(t).strip() for t in (alt.get("node_types") or []) if str(t).strip()]
        if not alt_types:
            continue
        if all(any(_node_matches_type(n, at) for n in after_nodes) for at in alt_types):
            matched_alternatives.append(
                {
                    "node_types": alt_types,
                    "reason": str(alt.get("reason") or "合理替代方案").strip(),
                    "replaces": str(alt.get("replaces") or "").strip(),
                }
            )

    def _find_alternative_for(expected_type: str) -> dict[str, Any] | None:
        for alt in matched_alternatives:
            if not alt["replaces"] or _node_type_matches(alt["replaces"], expected_type):
                return alt
        return None

    # 1. Check errors and warnings on relevant (or selected) nodes
    selected_names = {
        str(n.get("name") or "").strip()
        for n in (after_snapshot.get("selected_nodes") or [])
        if isinstance(n, dict) and n.get("name")
    }
    relevant_nodes = [
        n
        for n in after_nodes
        if (n["name"] and n["name"] in selected_names)
        or any(_node_matches_type(n, rt) for rt in relevant_types)
    ]
    for node in relevant_nodes:
        if node["errors"]:
            has_warning_or_error = True
            clean_errs = [_sanitize_text(e, max_len=140) for e in node["errors"][:3]]
            issues.append(
                {
                    "category": "warning_or_error",
                    "severity": "error",
                    "node_type": node["norm_type"] or node["raw_type"],
                    "errors": clean_errs,
                    "message": f"节点 {node['norm_type']} 出现报错：{'；'.join(clean_errs)}",
                }
            )
        elif node["warnings"]:
            has_warning_or_error = True
            clean_warns = [_sanitize_text(w, max_len=140) for w in node["warnings"][:3]]
            issues.append(
                {
                    "category": "warning_or_error",
                    "severity": "warning",
                    "node_type": node["norm_type"] or node["raw_type"],
                    "warnings": clean_warns,
                    "message": f"节点 {node['norm_type']} 出现警告：{'；'.join(clean_warns)}",
                }
            )

    # 2. Check required.node_types (honoring alternatives!)
    substituted_types: set[str] = set()
    for req_type in req_node_types:
        if any(_node_matches_type(n, req_type) for n in after_nodes):
            passed_items.append(f"已创建节点 {normalize_node_type(req_type)}")
        else:
            alt = _find_alternative_for(req_type)
            if alt is not None:
                substituted_types.add(normalize_node_type(req_type))
                has_reasonable_deviation = True
                alt_label = " + ".join(alt["node_types"])
                passed_items.append(f"已使用合理替代节点 {alt_label}（替代 {req_type}）")
                issues.append(
                    {
                        "category": "reasonable_alternative",
                        "severity": "info",
                        "expected_node_type": normalize_node_type(req_type),
                        "actual_node_types": [normalize_node_type(x) for x in alt["node_types"]],
                        "reason": alt["reason"],
                        "message": f"使用 {alt_label} 替代了 {req_type}（{alt['reason']}），属于合理方案，不算错",
                    }
                )
            else:
                has_missing_node = True
                issues.append(
                    {
                        "category": "missing_node",
                        "severity": "error",
                        "node_type": normalize_node_type(req_type),
                        "message": f"尚未找到必要节点 {req_type}",
                    }
                )

    # 3. Check required.connections (strictly separating disconnected vs wrong_connection)
    for conn_rule in req_connections:
        from_type = str(conn_rule.get("from_type") or "").strip()
        to_type = str(conn_rule.get("to_type") or "").strip()
        if not from_type or not to_type:
            continue
        if normalize_node_type(from_type) in substituted_types or normalize_node_type(to_type) in substituted_types:
            continue

        exp_to_in = conn_rule.get("to_input")
        exp_to_in_int = int(exp_to_in) if exp_to_in is not None else 0
        exp_from_out = conn_rule.get("from_output")
        exp_from_out_int = int(exp_from_out) if exp_from_out is not None else None

        target_nodes = [n for n in after_nodes if _node_matches_type(n, to_type)]
        if not target_nodes:
            has_disconnected = True
            issues.append(
                {
                    "category": "disconnected",
                    "severity": "error",
                    "from_type": normalize_node_type(from_type),
                    "to_type": normalize_node_type(to_type),
                    "to_input": exp_to_in_int,
                    "message": f"目标节点 {to_type} 尚未创建或未与 {from_type} 接通",
                }
            )
            continue

        # Gather all incoming connections to any matching target node
        target_names = {n["name"] for n in target_nodes if n["name"]}
        incoming = [
            c
            for c in after_conns
            if (c["to_name"] and c["to_name"] in target_names)
            or _node_type_matches(c["to_type"], to_type)
        ]

        # Exact match?
        exact_match = any(
            _node_type_matches(c["from_type"], from_type)
            and c["to_input"] == exp_to_in_int
            and (exp_from_out_int is None or c["from_output"] == exp_from_out_int)
            for c in incoming
        )
        if exact_match:
            passed_items.append(f"已正确连接 {from_type} → {to_type}（输入口 {exp_to_in_int}）")
            continue

        # Check wrong_connection subcases:
        # Subcase A: Something IS connected to exp_to_in_int, but wrong source type or wrong output port
        on_expected_port = [c for c in incoming if c["to_input"] == exp_to_in_int]
        # Subcase B: Expected from_type IS connected to target node, but on a different input port!
        same_source_other_port = [
            c
            for c in incoming
            if _node_type_matches(c["from_type"], from_type) and c["to_input"] != exp_to_in_int
        ]

        if on_expected_port:
            has_wrong_connection = True
            actual_c = on_expected_port[0]
            if _node_type_matches(actual_c["from_type"], from_type) and exp_from_out_int is not None:
                msg = (
                    f"{to_type} 的输入口 {exp_to_in_int} 接到了 {from_type} 的输出口 {actual_c['from_output']}，"
                    f"预期应接输出口 {exp_from_out_int}"
                )
            else:
                msg = (
                    f"{to_type} 的输入口 {exp_to_in_int} 当前接的是 {actual_c['from_norm_type'] or '未知节点'}，"
                    f"预期应接 {from_type}"
                )
            issues.append(
                {
                    "category": "wrong_connection",
                    "severity": "error",
                    "expected_from_type": normalize_node_type(from_type),
                    "actual_from_type": actual_c["from_norm_type"],
                    "to_type": normalize_node_type(to_type),
                    "expected_to_input": exp_to_in_int,
                    "actual_to_input": actual_c["to_input"],
                    "message": msg,
                }
            )
        elif same_source_other_port:
            has_wrong_connection = True
            actual_c = same_source_other_port[0]
            msg = (
                f"{from_type} 当前接到了 {to_type} 的输入口 {actual_c['to_input']}，"
                f"预期应接到输入口 {exp_to_in_int}"
            )
            issues.append(
                {
                    "category": "wrong_connection",
                    "severity": "error",
                    "expected_from_type": normalize_node_type(from_type),
                    "actual_from_type": actual_c["from_norm_type"],
                    "to_type": normalize_node_type(to_type),
                    "expected_to_input": exp_to_in_int,
                    "actual_to_input": actual_c["to_input"],
                    "message": msg,
                }
            )
        else:
            has_disconnected = True
            issues.append(
                {
                    "category": "disconnected",
                    "severity": "error",
                    "from_type": normalize_node_type(from_type),
                    "to_type": normalize_node_type(to_type),
                    "to_input": exp_to_in_int,
                    "message": f"{to_type} 的输入口 {exp_to_in_int} 未连线（预期由 {from_type} 接入）",
                }
            )

    # 4. Check required.display_node_type (blue Display Flag)
    if req_display_type and normalize_node_type(req_display_type) not in substituted_types:
        display_types = _extract_display_node_types(after_snapshot, after_nodes)
        display_matched = any(_node_matches_type(n, req_display_type) for n in after_nodes if n["is_display"]) or any(
            _node_type_matches(dt, req_display_type) for dt in display_types
        )
        if display_matched:
            passed_items.append(f"蓝灯（Display Flag）已切到 {req_display_type}")
        else:
            alt = _find_alternative_for(req_display_type)
            if alt and any(
                any(_node_type_matches(dt, at) for at in alt["node_types"])
                for dt in display_types
            ):
                passed_items.append(f"蓝灯已切到替代节点 {'/'.join(alt['node_types'])}")
            else:
                has_missing_param = True
                actual_disp = normalize_node_type(display_types[0]) if display_types else "未检测到"
                issues.append(
                    {
                        "category": "display_flag",
                        "severity": "error",
                        "expected_display_node_type": normalize_node_type(req_display_type),
                        "actual_display_node_type": actual_disp,
                        "message": f"蓝灯（Display Flag）当前在 {actual_disp}，预期应点亮 {req_display_type}",
                    }
                )

    # 5. Check required.params
    for prule in req_params:
        node_type = str(prule.get("node_type") or "").strip()
        parm_name = str(prule.get("parm") or "").strip()
        label = str(prule.get("label") or parm_name).strip()
        op = str(prule.get("op") or "eq").strip().lower()
        expected_val = prule.get("expected")
        tolerance = prule.get("tolerance")
        if not parm_name:
            continue
        if node_type and normalize_node_type(node_type) in substituted_types:
            continue

        cand_nodes = (
            [n for n in after_nodes if _node_matches_type(n, node_type)]
            if node_type
            else after_nodes
        )
        if not cand_nodes:
            has_missing_param = True
            issues.append(
                {
                    "category": "missing_param",
                    "severity": "error",
                    "node_type": normalize_node_type(node_type),
                    "parm": parm_name,
                    "label": label,
                    "op": op,
                    "expected": _sanitize_value(expected_val),
                    "actual": None,
                    "message": f"未找到节点 {node_type}，无法检查必要参数 {label}",
                }
            )
            continue

        matched_any = False
        inconclusive_reason = ""
        last_failure_detail = ""
        last_actual: Any = None
        found_param_on_any = False

        for node in cand_nodes:
            found, actual_val, pmeta = _lookup_param(
                node["params"],
                node["param_meta"],
                parm_name,
                label,
                expected=expected_val,
                node_type=node_type or node["raw_type"],
            )
            if not found:
                continue
            found_param_on_any = True
            last_actual = actual_val

            # Locate matching before value for "changed" operator
            before_found = False
            before_val: Any = None
            if op == "changed" and before_nodes:
                b_node = next(
                    (bn for bn in before_nodes if node["name"] and bn["name"] == node["name"]),
                    None,
                )
                if b_node is None and node["norm_type"]:
                    b_node = next(
                        (bn for bn in before_nodes if bn["norm_type"] == node["norm_type"]),
                        None,
                    )
                if b_node is not None:
                    before_found, before_val, _ = _lookup_param(
                        b_node["params"],
                        b_node["param_meta"],
                        parm_name,
                        label,
                        expected=expected_val,
                        node_type=node_type or b_node["raw_type"],
                    )

            ok, detail = _evaluate_param_op(op, actual_val, expected_val, tolerance, before_found, before_val, pmeta)
            if ok is True:
                matched_any = True
                break
            if ok is None:
                inconclusive_reason = detail
            else:
                last_failure_detail = detail

        if matched_any:
            passed_items.append(f"必要参数 {label} 符合要求")
        elif not found_param_on_any:
            has_missing_param = True
            issues.append(
                {
                    "category": "missing_param",
                    "severity": "error",
                    "node_type": normalize_node_type(node_type),
                    "parm": parm_name,
                    "label": label,
                    "op": op,
                    "expected": _sanitize_value(expected_val),
                    "actual": None,
                    "message": f"节点 {node_type or '当前节点'} 中未读取到必要参数 {label}（{parm_name}）",
                }
            )
        elif inconclusive_reason and not last_failure_detail:
            has_inconclusive_param = True
            issues.append(
                {
                    "category": "inconclusive_param",
                    "severity": "info",
                    "node_type": normalize_node_type(node_type),
                    "parm": parm_name,
                    "label": label,
                    "message": f"参数 {label}：{inconclusive_reason}",
                }
            )
        else:
            has_missing_param = True
            concise = _build_concise_param_diff(label, last_actual, expected_val)
            issues.append(
                {
                    "category": "missing_param",
                    "severity": "error",
                    "node_type": normalize_node_type(node_type),
                    "parm": parm_name,
                    "label": label,
                    "op": op,
                    "expected": _sanitize_value(expected_val),
                    "actual": _sanitize_value(last_actual),
                    "concise_diff": concise,
                    "message": f"{concise}（{last_failure_detail}）",
                }
            )

    # 6. Check adjustable parameters (NEVER marked as error -> reasonable_deviation)
    for arule in adjustable:
        if not isinstance(arule, dict):
            continue
        node_type = str(arule.get("node_type") or "").strip()
        parm_name = str(arule.get("parm") or "").strip()
        label = str(arule.get("label") or parm_name).strip()
        reference = arule.get("reference")
        min_val = arule.get("min")
        max_val = arule.get("max")
        tolerance = arule.get("tolerance")
        note = str(arule.get("note") or "可按自己想要的视觉效果自由调节").strip()
        if not parm_name:
            continue

        cand_nodes = (
            [n for n in after_nodes if _node_matches_type(n, node_type)]
            if node_type
            else after_nodes
        )
        found = False
        actual_val: Any = None
        for node in cand_nodes:
            f_ok, val, _ = _lookup_param(
                node["params"],
                node["param_meta"],
                parm_name,
                label,
                expected=reference,
                node_type=node_type or node["raw_type"],
            )
            if f_ok:
                found = True
                actual_val = val
                break
        if not found:
            continue

        a_num = _to_float(actual_val)
        ref_num = _to_float(reference)
        min_num = _to_float(min_val)
        max_num = _to_float(max_val)

        deviated = False
        out_of_range = False

        if isinstance(actual_val, (list, tuple)) and isinstance(reference, (list, tuple)):
            if len(actual_val) != len(reference):
                deviated = True
            else:
                for av, rv in zip(actual_val, reference):
                    an, rn = _to_float(av), _to_float(rv)
                    if an is not None and rn is not None:
                        tol = float(tolerance) if tolerance is not None else max(1e-4, abs(rn) * 0.05)
                        if abs(an - rn) > tol:
                            deviated = True
                            break
                    elif str(av).strip().lower() != str(rv).strip().lower():
                        deviated = True
                        break
        elif a_num is not None:
            if min_num is not None and a_num < min_num:
                deviated = True
                out_of_range = True
            if max_num is not None and a_num > max_num:
                deviated = True
                out_of_range = True
            if not deviated and ref_num is not None:
                tol = float(tolerance) if tolerance is not None else max(1e-4, abs(ref_num) * 0.05)
                if abs(a_num - ref_num) > tol:
                    deviated = True
        elif reference is not None:
            if str(actual_val).strip().lower() != str(reference).strip().lower():
                deviated = True

        if deviated:
            has_reasonable_deviation = True
            range_hint = ""
            if min_num is not None or max_num is not None:
                lo_s = f"{min_num:g}" if min_num is not None else "-∞"
                hi_s = f"{max_num:g}" if max_num is not None else "+∞"
                range_hint = f"，参考建议区间 [{lo_s}, {hi_s}]"
            ref_part = f"参考值 {reference}" if reference is not None else "参考值"
            qualifier = "超出参考建议区间，仍属可自由调节项" if out_of_range else "与教程参考值略有差异，属合理自由调节"
            issues.append(
                {
                    "category": "reasonable_deviation",
                    "severity": "info",
                    "node_type": normalize_node_type(node_type),
                    "parm": parm_name,
                    "label": label,
                    "reference": _sanitize_value(reference),
                    "actual": _sanitize_value(actual_val),
                    "min": min_num,
                    "max": max_num,
                    "note": note,
                    "message": f"可调节参数 {label} 当前为 {actual_val}（{ref_part}{range_hint}；{qualifier}：{note}）",
                }
            )
        else:
            passed_items.append(f"可调节参数 {label} 在参考值附近（{actual_val}）")

    # Determine final status strictly by priority
    if has_warning_or_error:
        status = "warning_or_error"
        headline = "检测到节点报错或警告，建议先处理"
    elif has_wrong_connection:
        status = "wrong_connection"
        headline = "节点连线接错来源或端口"
    elif has_disconnected:
        status = "disconnected"
        headline = "当前场景为空，尚未创建必要节点" if is_empty_scene else "节点尚未接通或缺少上游连线"
    elif has_missing_param or has_missing_node:
        status = "missing_param"
        if is_empty_scene:
            headline = "当前场景为空，尚未创建必要节点"
        else:
            headline = "缺少必要节点或必要参数设置" if has_missing_node else "遗漏了本步的必要参数或蓝灯设置"
    elif has_inconclusive_param and not passed_items:
        status = "inconclusive"
        headline = "缺少步骤前基准快照，暂无法确认变化"
    elif has_reasonable_deviation:
        status = "reasonable_deviation"
        headline = "必要条件已通过（存在合理的自由调节差异，不算错）"
    elif not passed_items:
        # Strict anti-false-pass gate: NEVER pass with zero verified evidence!
        status = "inconclusive"
        headline = "无法确认：未读取到本步可核验的节点或参数证据"
        issues.append(
            {
                "category": "no_verified_evidence",
                "severity": "info",
                "message": "当前快照中未匹配到本步对应的节点或参数证据，已拒绝自动判通过",
            }
        )
    else:
        status = "matched"
        headline = "这一步已正确完成！"

    local_explanation = _build_local_explanation(step, status, passed_items, issues)
    minimal_payload = _build_minimal_diff_payload(step, status, passed_items, issues)

    return StepCheckResult(
        status=status,
        headline=headline,
        passed_items=passed_items,
        issues=issues,
        local_explanation=local_explanation,
        minimal_diff_payload=minimal_payload,
    )
