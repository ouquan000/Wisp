"""Atomic per-chunk cache and resume verification engine for Wisp chunked planning.

Stores per-chunk planner results under ``work/chunk_cache/<guide_id>/`` with:
- Deterministic SHA-256 cache keys covering format version, source fingerprint,
  chunk time range, per-chunk inputs & preprocessing params, model params, and prompts.
- Strict atomic writes (same-dir unique temp file + flush + fsync + os.replace)
  to prevent half-written/corrupted cache files on crash or interruption.
- Strict resume validation (format version, cache key, chunk index, and caller
  payload validator) so corrupted, tampered, or stale cache files never poison a run.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
import weakref
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal, Mapping, Sequence

import config
from core.guide_store import sanitize_guide_id

if TYPE_CHECKING:
    from core.ingest import ExtractedFrame

CHUNK_CACHE_FORMAT_VERSION = "2026-12-26.v1"

ChunkCacheReason = Literal[
    "ok",
    "missing",
    "corrupted_json",
    "version_mismatch",
    "key_mismatch",
    "invalid_payload",
]

_SHA256_CHUNK_BYTES = 64 * 1024
_REPLACE_MAX_RETRIES = 5
_REPLACE_RETRY_BASE_SEC = 0.015

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: weakref.WeakValueDictionary[str, threading.Lock] = weakref.WeakValueDictionary()


@dataclass(frozen=True)
class ChunkCacheLookup:
    """Result of loading and validating a cached chunk entry."""

    hit: bool
    reason: ChunkCacheReason
    entry: dict[str, Any] | None = None


def _get_path_lock(path: Path) -> threading.Lock:
    """Return a per-path in-process lock to serialize concurrent writes to the same file."""
    key = os.path.normcase(str(path.resolve()))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


def _validate_chunk_index(chunk_index: int) -> int:
    if isinstance(chunk_index, bool) or not isinstance(chunk_index, int):
        raise TypeError(f"chunk_index must be an int, got {type(chunk_index).__name__}")
    if chunk_index < 0:
        raise ValueError(f"chunk_index must be non-negative, got {chunk_index}")
    return chunk_index


def _round_sec(value: float, digits: int = 3) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"time value must be numeric, got {type(value).__name__}")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"time value must be finite, got {value!r}")
    rounded = round(num, digits)
    return 0.0 if rounded == 0.0 else rounded


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _normalize_for_json(value: Any) -> Any:
    """Recursively normalize arbitrary Python containers into deterministic JSON-safe values."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float cannot be hashed deterministically: {value!r}")
        rounded = round(value, 6)
        return 0.0 if rounded == 0.0 else rounded
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {
            str(k): _normalize_for_json(v)
            for k, v in sorted(value.items(), key=lambda item: str(item[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_normalize_for_json(item) for item in value]
    if isinstance(value, (set, frozenset)):
        normalized = [_normalize_for_json(item) for item in value]
        return sorted(normalized, key=_canonical_json)
    return str(value)


def sanitize_namespace(namespace: str) -> str:
    """Sanitize an optional cache namespace into a safe filename prefix."""
    raw = (namespace or "").strip()
    if not raw:
        return ""
    cleaned = re.sub(r"[^A-Za-z0-9_\-]", "_", raw).strip("_")[:64]
    if cleaned:
        return cleaned
    return f"ns_{sha256_text(raw)[:8]}"


def chunk_cache_dir(guide_id: str, work_dir: Path | None = None) -> Path:
    """Return the per-guide chunk cache directory under work/chunk_cache/<guide_id>/."""
    base = Path(work_dir) if work_dir is not None else config.WORK_DIR
    return base / "chunk_cache" / sanitize_guide_id(guide_id)


def chunk_cache_file(cache_dir: Path, chunk_index: int, namespace: str = "") -> Path:
    """Return the cache file path for a chunk, optionally scoped by a sanitized namespace."""
    idx = _validate_chunk_index(chunk_index)
    ns = sanitize_namespace(namespace)
    filename = f"{ns}_chunk_{idx:03d}.json" if ns else f"chunk_{idx:03d}.json"
    return Path(cache_dir) / filename


def sha256_text(text: str) -> str:
    """Return the lowercase hex SHA-256 digest of a UTF-8 string."""
    content = "" if text is None else str(text)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def sha256_file(path: Path | str) -> str:
    """Stream-hash a file with SHA-256; return ``'missing'`` if the file does not exist."""
    file_path = Path(path)
    if not file_path.is_file():
        return "missing"
    hasher = hashlib.sha256()
    try:
        with file_path.open("rb") as fh:
            while True:
                chunk = fh.read(_SHA256_CHUNK_BYTES)
                if not chunk:
                    break
                hasher.update(chunk)
    except OSError:
        return "missing"
    return hasher.hexdigest()


def build_frame_fingerprints(frames: Sequence[ExtractedFrame]) -> list[tuple[str, str]]:
    """Compute ``[(rel_path, sha256_file(abs_path))]`` fingerprints for a sequence of frames."""
    return [(str(frame.rel_path), sha256_file(frame.abs_path)) for frame in frames]


def build_source_fingerprint(
    guide_id: str,
    subtitles_text: str,
    frames: Sequence[ExtractedFrame],
) -> str:
    """Build a stable SHA-256 fingerprint for a guide's source inputs (id, subtitles, all frames)."""
    frame_records = [
        [str(frame.rel_path), _round_sec(frame.timestamp_sec, digits=2), sha256_file(frame.abs_path)]
        for frame in frames
    ]
    descriptor = {
        "guide_id": str(guide_id),
        "subtitles_sha256": sha256_text(subtitles_text),
        "frames": frame_records,
    }
    return sha256_text(_canonical_json(descriptor))


def _resolve_text_hash(
    raw_value: str | None,
    precomputed_hash: str | None,
    *,
    raw_name: str,
    hash_name: str,
) -> str:
    if raw_value is not None and precomputed_hash is not None:
        raise ValueError(f"Pass either '{raw_name}' or '{hash_name}', not both.")
    if precomputed_hash is not None:
        return str(precomputed_hash).strip().lower()
    return sha256_text(raw_value or "")


def compute_chunk_cache_key(
    *,
    source_fingerprint: str,
    chunk_index: int,
    core_start_sec: float,
    core_end_sec: float,
    window_start_sec: float,
    window_end_sec: float,
    frames: Sequence[ExtractedFrame] | None = None,
    frame_fingerprints: Sequence[tuple[str, str]] | None = None,
    subtitle_slice: str | None = None,
    subtitle_slice_sha256: str | None = None,
    ocr_slice: str | None = None,
    ocr_slice_sha256: str | None = None,
    profile_id: str,
    preprocess_params: Mapping[str, Any] | None = None,
    model: str,
    temperature: float | None = None,
    reasoning_effort: str | None = None,
    system_prompt: str | None = None,
    system_prompt_sha256: str | None = None,
    user_text: str | None = None,
    user_text_sha256: str | None = None,
    format_version: str = CHUNK_CACHE_FORMAT_VERSION,
) -> str:
    """Compute a deterministic SHA-256 cache key across all 6 invalidation dimensions.

    Dimensions included:
    1. ``format_version``: cache schema version.
    2. ``source``: guide source fingerprint.
    3. ``range``: chunk_index + core/window start & end seconds (rounded to 3 decimals).
    4. ``input_and_preprocess``: per-chunk frame fingerprints, subtitle/OCR slice hashes,
       profile_id, and preprocessing parameters.
    5. ``model_params``: model identifier, temperature, reasoning_effort.
    6. ``prompts``: system prompt SHA-256 and user prompt text SHA-256.
    """
    idx = _validate_chunk_index(chunk_index)

    if frames is not None and frame_fingerprints is not None:
        raise ValueError("Pass either 'frames' or 'frame_fingerprints', not both.")
    if frame_fingerprints is not None:
        resolved_frames = [[str(rel), str(digest)] for rel, digest in frame_fingerprints]
    elif frames is not None:
        resolved_frames = [[rel, digest] for rel, digest in build_frame_fingerprints(frames)]
    else:
        resolved_frames = []

    sub_hash = _resolve_text_hash(
        subtitle_slice,
        subtitle_slice_sha256,
        raw_name="subtitle_slice",
        hash_name="subtitle_slice_sha256",
    )
    ocr_hash = _resolve_text_hash(
        ocr_slice,
        ocr_slice_sha256,
        raw_name="ocr_slice",
        hash_name="ocr_slice_sha256",
    )
    sys_hash = _resolve_text_hash(
        system_prompt,
        system_prompt_sha256,
        raw_name="system_prompt",
        hash_name="system_prompt_sha256",
    )
    usr_hash = _resolve_text_hash(
        user_text,
        user_text_sha256,
        raw_name="user_text",
        hash_name="user_text_sha256",
    )

    norm_temp: float | None
    if temperature is None:
        norm_temp = None
    else:
        if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
            raise TypeError(f"temperature must be numeric or None, got {type(temperature).__name__}")
        temp_f = float(temperature)
        if not math.isfinite(temp_f):
            raise ValueError(f"temperature must be finite, got {temperature!r}")
        rounded_temp = round(temp_f, 6)
        norm_temp = 0.0 if rounded_temp == 0.0 else rounded_temp

    norm_effort = (
        None
        if reasoning_effort is None or not str(reasoning_effort).strip()
        else str(reasoning_effort).strip()
    )

    key_material = {
        "format_version": str(format_version),
        "source": str(source_fingerprint),
        "range": {
            "chunk_index": idx,
            "core_start_sec": _round_sec(core_start_sec, digits=3),
            "core_end_sec": _round_sec(core_end_sec, digits=3),
            "window_start_sec": _round_sec(window_start_sec, digits=3),
            "window_end_sec": _round_sec(window_end_sec, digits=3),
        },
        "input_and_preprocess": {
            "frames": resolved_frames,
            "subtitle_slice_sha256": sub_hash,
            "ocr_slice_sha256": ocr_hash,
            "profile_id": str(profile_id),
            "preprocess_params": _normalize_for_json(dict(preprocess_params or {})),
        },
        "model_params": {
            "model": str(model),
            "temperature": norm_temp,
            "reasoning_effort": norm_effort,
        },
        "prompts": {
            "system_prompt_sha256": sys_hash,
            "user_text_sha256": usr_hash,
        },
    }
    return sha256_text(_canonical_json(key_material))


def _atomic_replace(tmp_path: Path, target_path: Path) -> None:
    """Replace ``target_path`` with ``tmp_path``, retrying brief Windows sharing locks."""
    for attempt in range(_REPLACE_MAX_RETRIES):
        try:
            os.replace(tmp_path, target_path)
            return
        except PermissionError:
            if attempt >= _REPLACE_MAX_RETRIES - 1:
                raise
            time.sleep(_REPLACE_RETRY_BASE_SEC * (attempt + 1))


def save_chunk_cache(
    cache_path: Path,
    *,
    cache_key: str,
    chunk_index: int,
    model_used: str,
    payload: dict[str, Any],
    range_info: dict[str, Any],
    usage: dict[str, Any] | None = None,
    elapsed_sec: float | None = None,
) -> Path:
    """Atomically write a validated chunk cache entry to disk.

    Writes to a unique same-directory temporary file, flushes + fsyncs, and
    atomically moves it into place via ``os.replace``. Cleans up the temp file
    on any failure so half-written files are never left behind.
    """
    idx = _validate_chunk_index(chunk_index)
    if not isinstance(payload, dict):
        raise TypeError(f"payload must be a dict, got {type(payload).__name__}")
    if not isinstance(range_info, dict):
        raise TypeError(f"range_info must be a dict, got {type(range_info).__name__}")
    if usage is not None and not isinstance(usage, dict):
        raise TypeError(f"usage must be a dict or None, got {type(usage).__name__}")

    norm_elapsed: float | None = None
    if elapsed_sec is not None:
        if isinstance(elapsed_sec, bool) or not isinstance(elapsed_sec, (int, float)):
            raise TypeError(f"elapsed_sec must be numeric or None, got {type(elapsed_sec).__name__}")
        el_f = float(elapsed_sec)
        if not math.isfinite(el_f):
            raise ValueError(f"elapsed_sec must be finite, got {elapsed_sec!r}")
        norm_elapsed = round(el_f, 3)

    target_path = Path(cache_path)
    entry: dict[str, Any] = {
        "format_version": CHUNK_CACHE_FORMAT_VERSION,
        "cache_key": str(cache_key),
        "chunk_index": idx,
        "model_used": str(model_used),
        "range_info": dict(range_info),
        "usage": dict(usage) if usage is not None else None,
        "elapsed_sec": norm_elapsed,
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "payload": payload,
    }
    serialized = json.dumps(entry, ensure_ascii=False, indent=2) + "\n"

    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = (
        f".{target_path.name}.tmp."
        f"{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}"
    )
    tmp_path = target_path.parent / tmp_name

    path_lock = _get_path_lock(target_path)
    with path_lock:
        try:
            with tmp_path.open("x", encoding="utf-8", newline="\n") as fh:
                fh.write(serialized)
                fh.flush()
                os.fsync(fh.fileno())
            _atomic_replace(tmp_path, target_path)
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    return target_path


def load_valid_chunk_cache(
    cache_path: Path,
    *,
    expected_cache_key: str,
    expected_chunk_index: int,
    payload_validator: Callable[[dict[str, Any]], dict[str, Any]],
) -> ChunkCacheLookup:
    """Load and strictly verify a chunk cache entry before resuming from it."""
    expected_idx = _validate_chunk_index(expected_chunk_index)
    path = Path(cache_path)

    if not path.is_file():
        return ChunkCacheLookup(hit=False, reason="missing", entry=None)

    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ChunkCacheLookup(hit=False, reason="missing", entry=None)
    except (OSError, UnicodeDecodeError):
        return ChunkCacheLookup(hit=False, reason="corrupted_json", entry=None)

    try:
        data = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError):
        return ChunkCacheLookup(hit=False, reason="corrupted_json", entry=None)

    if not isinstance(data, dict):
        return ChunkCacheLookup(hit=False, reason="corrupted_json", entry=None)

    if data.get("format_version") != CHUNK_CACHE_FORMAT_VERSION:
        return ChunkCacheLookup(hit=False, reason="version_mismatch", entry=None)

    stored_key = data.get("cache_key")
    stored_idx = data.get("chunk_index")
    if (
        not isinstance(stored_key, str)
        or stored_key != str(expected_cache_key)
        or isinstance(stored_idx, bool)
        or not isinstance(stored_idx, int)
        or stored_idx != expected_idx
    ):
        return ChunkCacheLookup(hit=False, reason="key_mismatch", entry=None)

    raw_payload = data.get("payload")
    if not isinstance(raw_payload, dict):
        return ChunkCacheLookup(hit=False, reason="invalid_payload", entry=None)

    try:
        validated_payload = payload_validator(raw_payload)
    except Exception:
        return ChunkCacheLookup(hit=False, reason="invalid_payload", entry=None)

    if not isinstance(validated_payload, dict):
        return ChunkCacheLookup(hit=False, reason="invalid_payload", entry=None)

    updated_entry = dict(data)
    updated_entry["payload"] = validated_payload
    return ChunkCacheLookup(hit=True, reason="ok", entry=updated_entry)


def _sanitize_numeric_dict(raw: Any) -> dict[str, int | float] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, int | float] = {}
    for k, v in raw.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
            out[str(k)] = v
    return out


def inspect_cache_dir(cache_dir: Path) -> list[dict[str, Any]]:
    """Return a desensitized summary list of cache files inside ``cache_dir``."""
    directory = Path(cache_dir)
    if not directory.is_dir():
        return []

    summaries: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        if path.name.startswith(".") or not path.is_file():
            continue

        try:
            size_bytes = path.stat().st_size
        except OSError:
            continue

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            summaries.append(
                {
                    "file_name": path.name,
                    "status": "corrupted_json",
                    "size_bytes": size_bytes,
                }
            )
            continue

        if not isinstance(data, dict):
            summaries.append(
                {
                    "file_name": path.name,
                    "status": "corrupted_json",
                    "size_bytes": size_bytes,
                }
            )
            continue

        fmt_ver = data.get("format_version")
        status = "ok" if fmt_ver == CHUNK_CACHE_FORMAT_VERSION else "version_mismatch"

        chunk_idx = data.get("chunk_index")
        valid_idx = chunk_idx if isinstance(chunk_idx, int) and not isinstance(chunk_idx, bool) else None

        cache_key = data.get("cache_key")
        key_prefix = str(cache_key)[:12] if isinstance(cache_key, str) else ""

        payload = data.get("payload")
        step_count: int | None = None
        payload_keys: list[str] = []
        if isinstance(payload, dict):
            payload_keys = sorted(str(k) for k in payload.keys())
            steps = payload.get("steps")
            if isinstance(steps, list):
                step_count = len(steps)

        range_info = data.get("range_info")
        safe_range = _sanitize_numeric_dict(range_info)

        elapsed = data.get("elapsed_sec")
        safe_elapsed = (
            float(elapsed)
            if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool) and math.isfinite(float(elapsed))
            else None
        )

        summaries.append(
            {
                "file_name": path.name,
                "status": status,
                "format_version": str(fmt_ver) if fmt_ver is not None else None,
                "chunk_index": valid_idx,
                "cache_key_prefix": key_prefix,
                "model_used": str(data.get("model_used")) if data.get("model_used") is not None else None,
                "range_info": safe_range,
                "usage": _sanitize_numeric_dict(data.get("usage")),
                "elapsed_sec": safe_elapsed,
                "saved_at": str(data.get("saved_at")) if data.get("saved_at") is not None else None,
                "step_count": step_count,
                "payload_keys": payload_keys,
                "size_bytes": size_bytes,
            }
        )

    summaries.sort(
        key=lambda item: (
            item.get("chunk_index") if isinstance(item.get("chunk_index"), int) else 10**9,
            str(item.get("file_name", "")),
        )
    )
    return summaries
