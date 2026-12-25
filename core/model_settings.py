"""Secure model connection settings & URL-scoped Windows Credential Manager store.

Design guarantees:
- Zero third-party dependencies: uses Python standard library `ctypes` -> `advapi32.dll`
  (`CredWriteW` / `CredReadW` / `CredDeleteW` / `CredFree`).
- Strict URL isolation: each credential TargetName is bound to the SHA-256 hash of the
  normalized `base_url`. Switching `base_url` never copies or leaks a previous URL's key.
- Safe fallback: if Windows Credential Manager is unavailable (or non-Windows), keys are
  stored only in process memory (`storage_mode="session_only"`), never written to disk.
- Non-sensitive configuration (`base_url`, per-role models, `strict_channel_lock`) is
  persisted to `WORK_DIR / "model_settings.json"` with secret fields forcefully stripped.
- Redaction helper prevents secrets from leaking into errors, logs, or UI messages.
"""

from __future__ import annotations

from dataclasses import dataclass
import ctypes
from ctypes import wintypes
import hashlib
import json
from pathlib import Path
import re
import sys
import threading
from typing import Any

import httpx

import config

# Win32 Credential Manager constants
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168

STORAGE_MODE_WINCRED = "windows_credential_manager"
STORAGE_MODE_SESSION = "session_only"

_NON_SENSITIVE_KEYS = (
    "base_url",
    "planner_model",
    "reviewer_model",
    "advisor_model",
    "auto_profile_model",
    "strict_channel_lock",
)
_FORBIDDEN_DISK_KEY_TOKENS = ("api_key", "apikey", "token", "secret", "password", "authorization")

# Process-memory fallback store (only populated when Windows Credential Manager fails/unavailable)
_SESSION_KEYS: dict[str, str] = {}
_LOCK = threading.RLock()

# Redaction patterns for common API keys and auth headers
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._\-+/=]{4,})")
_AUTH_HEADER_RE = re.compile(r"(?i)\b(Authorization\s*[:=]\s*)(?:Bearer\s+)?([A-Za-z0-9._\-+/=]{4,})")
_KNOWN_TOKEN_RE = re.compile(
    r"(?i)(?:\bsk-[A-Za-z0-9_\-]{6,}|\bwb2api-[A-Za-z0-9_\-]{4,}|\bgh[pousr]_[A-Za-z0-9_\-]{6,})"
)
_KEY_KV_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|secret[_-]?key)\s*([:=])\s*(['\"]?)([A-Za-z0-9._\-+/=]{6,})\3"
)


# ---------------------------------------------------------------------------
# Win32 ctypes structures & bindings
# ---------------------------------------------------------------------------


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", _FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.c_void_p),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


_PCREDENTIALW = ctypes.POINTER(_CREDENTIALW)
_ADVAPI32: Any = None


def _get_advapi32() -> Any:
    """Load and configure advapi32.dll on Windows; return None if unavailable."""
    global _ADVAPI32
    if sys.platform != "win32":
        return None
    if _ADVAPI32 is not None:
        return _ADVAPI32
    try:
        dll = ctypes.WinDLL("advapi32", use_last_error=True)

        dll.CredWriteW.argtypes = [_PCREDENTIALW, wintypes.DWORD]
        dll.CredWriteW.restype = wintypes.BOOL

        dll.CredReadW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(_PCREDENTIALW),
        ]
        dll.CredReadW.restype = wintypes.BOOL

        dll.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        dll.CredDeleteW.restype = wintypes.BOOL

        dll.CredFree.argtypes = [wintypes.LPVOID]
        dll.CredFree.restype = None

        _ADVAPI32 = dll
        return _ADVAPI32
    except Exception:
        return None


def _is_win_cred_available() -> bool:
    return _get_advapi32() is not None


def _win_cred_write(target: str, secret: str) -> bool:
    """Write a UTF-16LE secret into Windows Credential Manager."""
    dll = _get_advapi32()
    if dll is None:
        return False
    blob_bytes = secret.encode("utf-16-le")
    blob_len = len(blob_bytes)
    blob_buf = (ctypes.c_ubyte * blob_len).from_buffer_copy(blob_bytes) if blob_len > 0 else None

    cred = _CREDENTIALW()
    cred.Flags = 0
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = target
    cred.Comment = "Wisp URL-scoped model API key"
    cred.CredentialBlobSize = blob_len
    cred.CredentialBlob = ctypes.addressof(blob_buf) if blob_buf is not None else None
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    cred.AttributeCount = 0
    cred.Attributes = None
    cred.TargetAlias = None
    cred.UserName = "Wisp"

    ok = dll.CredWriteW(ctypes.byref(cred), 0)
    return bool(ok)


def _win_cred_read(target: str) -> str | None:
    """Read a UTF-16LE secret from Windows Credential Manager.

    Returns:
      - secret string if found
      - None if not found (ERROR_NOT_FOUND)
    Raises OSError if the credential store itself is unavailable or errors out.
    """
    dll = _get_advapi32()
    if dll is None:
        raise OSError("Windows Credential Manager unavailable")

    pcred = _PCREDENTIALW()
    ok = dll.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(pcred))
    if not ok:
        err = ctypes.get_last_error()
        if err == ERROR_NOT_FOUND:
            return None
        raise OSError(f"CredReadW failed with Win32 error {err}")

    try:
        cred = pcred.contents
        if cred.CredentialBlob and cred.CredentialBlobSize > 0:
            raw = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
            return raw.decode("utf-16-le", errors="strict")
        return ""
    finally:
        if pcred:
            dll.CredFree(pcred)


def _win_cred_delete(target: str) -> bool:
    """Delete a credential from Windows Credential Manager (idempotent if not found)."""
    dll = _get_advapi32()
    if dll is None:
        return False
    ok = dll.CredDeleteW(target, CRED_TYPE_GENERIC, 0)
    if ok:
        return True
    err = ctypes.get_last_error()
    return err == ERROR_NOT_FOUND


# ---------------------------------------------------------------------------
# Public URL normalization, redaction & auth helpers
# ---------------------------------------------------------------------------


def normalize_base_url(url: str) -> str:
    """Trim surrounding whitespace and trailing slashes."""
    return str(url or "").strip().rstrip("/")


def credential_target_name(base_url: str) -> str:
    """Compute a deterministic Credential Manager TargetName bound to the normalized base_url."""
    norm_url = normalize_base_url(base_url)
    digest = hashlib.sha256(norm_url.encode("utf-8")).hexdigest()[:20]
    return f"Wisp:ModelApiKey:{digest}"


def redact_secret(text: str, secret: str = "") -> str:
    """Redact explicit secrets and common token patterns from logs/errors."""
    out = str(text or "")
    sec = str(secret or "").strip()
    if sec:
        out = out.replace(sec, "[REDACTED]")
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", out)
    out = _KNOWN_TOKEN_RE.sub("[REDACTED]", out)
    out = _KEY_KV_RE.sub(r"\1\2[REDACTED]", out)
    return out


def build_auth_headers(api_key: str) -> dict[str, str]:
    """Return Authorization Bearer header when api_key is non-empty, else empty dict."""
    key = str(api_key or "").strip()
    if not key:
        return {}
    return {"Authorization": f"Bearer {key}"}


# ---------------------------------------------------------------------------
# URL-scoped credential accessors
# ---------------------------------------------------------------------------


def _read_api_key_with_mode(base_url: str) -> tuple[str, str]:
    """Read API key strictly for `base_url`. Never falls back to other URLs or env vars."""
    norm_url = normalize_base_url(base_url)
    if not norm_url:
        mode = STORAGE_MODE_WINCRED if _is_win_cred_available() else STORAGE_MODE_SESSION
        return "", mode

    target = credential_target_name(norm_url)
    with _LOCK:
        wincred_ok = True
        try:
            stored = _win_cred_read(target)
        except Exception:
            wincred_ok = False
            stored = None

        if stored:
            return stored, STORAGE_MODE_WINCRED

        mem_secret = _SESSION_KEYS.get(norm_url, "")
        if mem_secret:
            return mem_secret, STORAGE_MODE_SESSION

        return "", (STORAGE_MODE_WINCRED if wincred_ok else STORAGE_MODE_SESSION)


def get_api_key_for_url(base_url: str) -> str:
    """Get stored API key exclusively for `base_url` (WinCred -> session memory, no cross-URL fallback)."""
    secret, _ = _read_api_key_with_mode(base_url)
    return secret


def _save_api_key_for_url(base_url: str, secret: str) -> str:
    """Store secret for `base_url` in Windows Credential Manager, falling back to session memory."""
    norm_url = normalize_base_url(base_url)
    clean_secret = str(secret or "").strip()
    if not norm_url or not clean_secret:
        return STORAGE_MODE_WINCRED if _is_win_cred_available() else STORAGE_MODE_SESSION

    target = credential_target_name(norm_url)
    with _LOCK:
        try:
            if _win_cred_write(target, clean_secret):
                _SESSION_KEYS.pop(norm_url, None)
                return STORAGE_MODE_WINCRED
        except Exception:
            pass

        # Safe fallback: process memory ONLY, never disk (clear any stale vault entry first)
        try:
            _win_cred_delete(target)
        except Exception:
            pass
        _SESSION_KEYS[norm_url] = clean_secret
        return STORAGE_MODE_SESSION


def _delete_api_key_for_url(base_url: str) -> None:
    norm_url = normalize_base_url(base_url)
    if not norm_url:
        return
    target = credential_target_name(norm_url)
    with _LOCK:
        _SESSION_KEYS.pop(norm_url, None)
        try:
            _win_cred_delete(target)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Non-sensitive JSON persistence (WORK_DIR / model_settings.json)
# ---------------------------------------------------------------------------


def settings_file_path() -> Path:
    return Path(config.WORK_DIR) / "model_settings.json"


def _default_non_sensitive_settings() -> dict[str, Any]:
    default_model = str(getattr(config, "DEFAULT_MODEL", "wb-panel/cn:deepseek-v4.1-flash")).strip()
    return {
        "base_url": normalize_base_url(getattr(config, "MAGPIE_BASE_URL", "http://127.0.0.1:3425/v1")),
        "planner_model": default_model,
        "reviewer_model": str(getattr(config, "REVIEWER_MODEL", default_model)).strip(),
        "advisor_model": default_model,
        "auto_profile_model": str(getattr(config, "AUTO_PROFILE_MODEL", default_model)).strip(),
        "strict_channel_lock": True,
    }


def _strip_sensitive_fields(data: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for key in _NON_SENSITIVE_KEYS:
        if key not in data:
            continue
        low = key.lower()
        if any(tok in low for tok in _FORBIDDEN_DISK_KEY_TOKENS):
            continue
        val = data[key]
        if key == "base_url":
            cleaned[key] = normalize_base_url(str(val))
        elif key == "strict_channel_lock":
            cleaned[key] = bool(val)
        else:
            cleaned[key] = str(val).strip()
    return cleaned


def _load_non_sensitive_settings() -> dict[str, Any]:
    defaults = _default_non_sensitive_settings()
    path = settings_file_path()
    if not path.exists():
        return defaults
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return defaults
    except Exception:
        return defaults

    merged = dict(defaults)
    for key in _NON_SENSITIVE_KEYS:
        if key not in raw:
            continue
        val = raw[key]
        if key == "base_url":
            norm = normalize_base_url(str(val))
            if norm:
                merged[key] = norm
        elif key == "strict_channel_lock":
            merged[key] = bool(val)
        else:
            sval = str(val or "").strip()
            if sval:
                merged[key] = sval
    return merged


def _write_non_sensitive_settings(settings: dict[str, Any]) -> None:
    safe_data = _strip_sensitive_fields(settings)
    path = settings_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(safe_data, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Public Runtime Config & Settings API
# ---------------------------------------------------------------------------


@dataclass
class ModelRuntimeConfig:
    base_url: str
    api_key: str
    planner_model: str
    reviewer_model: str
    advisor_model: str
    auto_profile_model: str
    strict_channel_lock: bool
    has_key: bool
    storage_mode: str

    def __repr__(self) -> str:
        masked = "[REDACTED]" if self.api_key else ""
        return (
            f"ModelRuntimeConfig("
            f"base_url={self.base_url!r}, "
            f"api_key={masked!r}, "
            f"planner_model={self.planner_model!r}, "
            f"reviewer_model={self.reviewer_model!r}, "
            f"advisor_model={self.advisor_model!r}, "
            f"auto_profile_model={self.auto_profile_model!r}, "
            f"strict_channel_lock={self.strict_channel_lock!r}, "
            f"has_key={self.has_key!r}, "
            f"storage_mode={self.storage_mode!r})"
        )


def get_runtime_settings() -> ModelRuntimeConfig:
    """Load effective runtime model configuration including URL-scoped API key."""
    with _LOCK:
        ns = _load_non_sensitive_settings()
        base_url = ns["base_url"]
        api_key, storage_mode = _read_api_key_with_mode(base_url)
        return ModelRuntimeConfig(
            base_url=base_url,
            api_key=api_key,
            planner_model=ns["planner_model"],
            reviewer_model=ns["reviewer_model"],
            advisor_model=ns["advisor_model"],
            auto_profile_model=ns["auto_profile_model"],
            strict_channel_lock=bool(ns["strict_channel_lock"]),
            has_key=bool(api_key),
            storage_mode=storage_mode,
        )


def get_public_settings() -> dict[str, Any]:
    """Return frontend-safe settings dict (never contains api_key)."""
    rt = get_runtime_settings()
    return {
        "base_url": rt.base_url,
        "has_key": rt.has_key,
        "storage_mode": rt.storage_mode,
        "planner_model": rt.planner_model,
        "reviewer_model": rt.reviewer_model,
        "advisor_model": rt.advisor_model,
        "auto_profile_model": rt.auto_profile_model,
        "strict_channel_lock": rt.strict_channel_lock,
    }


def save_settings(payload: dict[str, Any]) -> dict[str, Any]:
    """Persist non-sensitive settings and update URL-scoped credential safely.

    If `base_url` changes and no new non-empty `api_key` is provided, the old
    URL's credential is NEVER copied to the new URL.
    """
    if not isinstance(payload, dict):
        raise ValueError("settings payload must be a dict")

    with _LOCK:
        current = _load_non_sensitive_settings()
        updated = dict(current)

        if "base_url" in payload:
            new_url = normalize_base_url(str(payload.get("base_url") or ""))
            if new_url:
                updated["base_url"] = new_url

        for key in ("planner_model", "reviewer_model", "advisor_model", "auto_profile_model"):
            if key in payload:
                val = str(payload.get(key) or "").strip()
                if val:
                    updated[key] = val

        if "strict_channel_lock" in payload:
            updated["strict_channel_lock"] = bool(payload["strict_channel_lock"])

        _write_non_sensitive_settings(updated)

        target_url = updated["base_url"]
        if payload.get("clear_key") is True:
            _delete_api_key_for_url(target_url)
        else:
            raw_key = payload.get("api_key")
            if isinstance(raw_key, str) and raw_key.strip():
                _save_api_key_for_url(target_url, raw_key.strip())

        return get_public_settings()


def clear_api_key(base_url: str | None = None) -> dict[str, Any]:
    """Delete the stored API key for the specified (or currently configured) base_url."""
    with _LOCK:
        if base_url is not None and str(base_url).strip():
            target_url = normalize_base_url(base_url)
        else:
            target_url = _load_non_sensitive_settings()["base_url"]
        _delete_api_key_for_url(target_url)
        return get_public_settings()


def test_connection(
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Probe `GET {base_url}/models` without leaking credentials across URLs."""
    current = get_runtime_settings()
    if base_url is not None and str(base_url).strip():
        norm_url = normalize_base_url(base_url)
    else:
        norm_url = current.base_url

    explicit_key = str(api_key).strip() if isinstance(api_key, str) and api_key.strip() else ""
    if explicit_key:
        effective_key = explicit_key
        storage_mode = (
            current.storage_mode
            if norm_url == current.base_url
            else (STORAGE_MODE_WINCRED if _is_win_cred_available() else STORAGE_MODE_SESSION)
        )
    elif norm_url == current.base_url:
        effective_key = current.api_key
        storage_mode = current.storage_mode
    else:
        # Different base_url without explicit key: NEVER borrow saved key from old base_url
        effective_key = ""
        storage_mode = STORAGE_MODE_WINCRED if _is_win_cred_available() else STORAGE_MODE_SESSION

    if not norm_url:
        return {
            "ok": False,
            "status": "error",
            "http_status": None,
            "models": [],
            "model_count": 0,
            "base_url": "",
            "has_key": bool(effective_key),
            "storage_mode": storage_mode,
            "message": "请先填写有效的模型服务地址（Base URL）",
        }

    headers = build_auth_headers(effective_key)
    http_timeout = httpx.Timeout(float(timeout), connect=min(float(timeout), 3.0))

    try:
        with httpx.Client(trust_env=False, timeout=http_timeout) as client:
            resp = client.get(f"{norm_url}/models", headers=headers)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.TimeoutException):
        return {
            "ok": False,
            "status": "offline",
            "http_status": None,
            "models": [],
            "model_count": 0,
            "base_url": norm_url,
            "has_key": bool(effective_key),
            "storage_mode": storage_mode,
            "message": "模型服务离线或无法连接",
        }
    except Exception as exc:
        safe_err = redact_secret(str(exc), effective_key)
        return {
            "ok": False,
            "status": "error",
            "http_status": None,
            "models": [],
            "model_count": 0,
            "base_url": norm_url,
            "has_key": bool(effective_key),
            "storage_mode": storage_mode,
            "message": f"连接检测异常：{safe_err}",
        }

    code = resp.status_code
    if code in (401, 403):
        return {
            "ok": False,
            "status": "auth_required",
            "http_status": code,
            "models": [],
            "model_count": 0,
            "base_url": norm_url,
            "has_key": bool(effective_key),
            "storage_mode": storage_mode,
            "message": "服务在线，但需要有效授权 API Key（HTTP 401/403）",
        }

    if code == 200:
        try:
            body = resp.json()
            raw_list = body.get("data") if isinstance(body, dict) else []
            models_set: set[str] = set()
            if isinstance(raw_list, list):
                for item in raw_list:
                    if isinstance(item, dict):
                        mid = str(item.get("id") or "").strip()
                        if mid:
                            models_set.add(mid)
            models = sorted(models_set)
        except Exception as exc:
            safe_err = redact_secret(str(exc), effective_key)
            return {
                "ok": False,
                "status": "error",
                "http_status": 200,
                "models": [],
                "model_count": 0,
                "base_url": norm_url,
                "has_key": bool(effective_key),
                "storage_mode": storage_mode,
                "message": f"服务返回了无法解析的模型列表：{safe_err}",
            }

        res: dict[str, Any] = {
            "ok": True,
            "status": "ready",
            "http_status": 200,
            "models": models,
            "model_count": len(models),
            "base_url": norm_url,
            "has_key": bool(effective_key),
            "storage_mode": storage_mode,
            "message": f"连接成功，可用模型 {len(models)} 个",
        }
        check_model = str(model or "").strip()
        if check_model and models:
            res["model_available"] = check_model in models
        return res

    safe_body = redact_secret(resp.text[:240], effective_key)
    msg = f"模型服务返回 HTTP {code}：{safe_body}" if safe_body else f"模型服务返回 HTTP {code}"
    return {
        "ok": False,
        "status": "error",
        "http_status": code,
        "models": [],
        "model_count": 0,
        "base_url": norm_url,
        "has_key": bool(effective_key),
        "storage_mode": storage_mode,
        "message": msg,
    }
