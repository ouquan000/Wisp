"""Bounded, tolerant JSON object extraction for AI responses.

Design constraints:
- Accepts raw JSON objects, Markdown fenced JSON blocks (```json ... ```), or a single
  outermost {...} object surrounded by brief prose.
- Prioritizes ```json blocks over unlabeled ``` blocks and skips non-JSON language fences
  (e.g. ```python, ```vex) so code examples never hijack structured output.
- Applies bounded trailing-comma cleanup OUTSIDE JSON string literals only when strict
  `json.loads` fails.
- Rejects non-standard JSON constants (`NaN`, `Infinity`, `-Infinity`).
- NEVER invents, guesses, or backfills missing keys or truncated content.
- Always raises `JsonParseError` with a clear, human-readable reason on failure.
"""

from __future__ import annotations

import json
import re
from typing import Any


class JsonParseError(ValueError):
    """Raised when an AI response cannot be parsed into a valid JSON object."""


# Match fenced blocks with optional language tag; require newline or whitespace after tag
_FENCE_RE = re.compile(r"```([A-Za-z0-9_-]*)(?:[ \t]*\r?\n|[ \t]+)([\s\S]*?)```")


def _reject_constant(token: str) -> Any:
    raise ValueError(f"不允许非标准 JSON 常量 {token!r}")


def _strip_trailing_commas_outside_strings(text: str) -> str:
    """Remove trailing commas before `}` or `]` outside quoted JSON strings."""
    out: list[str] = []
    n = len(text)
    i = 0
    in_string = False
    escaped = False

    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == ",":
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j < n and text[j] in "}]":
                # Skip this trailing comma
                i += 1
                continue

        out.append(ch)
        i += 1

    return "".join(out)


def _loads_dict_bounded(candidate: str) -> dict[str, Any]:
    """Parse candidate string into a dict, with bounded trailing-comma tolerance only."""
    try:
        obj = json.loads(candidate, parse_constant=_reject_constant)
    except ValueError as first_err:
        cleaned = _strip_trailing_commas_outside_strings(candidate)
        if cleaned != candidate:
            try:
                obj = json.loads(cleaned, parse_constant=_reject_constant)
            except ValueError as second_err:
                raise JsonParseError(f"JSON 语法无效：{second_err}") from second_err
        else:
            raise JsonParseError(f"JSON 语法无效：{first_err}") from first_err

    if not isinstance(obj, dict):
        raise JsonParseError(f"响应顶层必须是 JSON 对象（dict），实际为 {type(obj).__name__}")
    return obj


def _extract_outermost_braces(text: str) -> str:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return ""
    return text[start : end + 1].strip()


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Extract and parse a JSON object from an LLM text response without inventing content."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise JsonParseError("模型返回内容为空")

    text = raw_text.strip()

    # 1. Fast path: direct JSON object (or direct with trailing commas)
    if text.startswith("{"):
        try:
            return _loads_dict_bounded(text)
        except JsonParseError as direct_err:
            braced = _extract_outermost_braces(text)
            if braced and braced != text:
                return _loads_dict_bounded(braced)
            raise direct_err

    # 2. Markdown fenced blocks: prioritize explicit ```json blocks, then unlabeled ``` blocks,
    #    explicitly skipping other language tags (e.g., ```python, ```vex)
    json_blocks: list[str] = []
    unlabeled_blocks: list[str] = []
    for lang, body in _FENCE_RE.findall(text):
        tag = (lang or "").strip().lower()
        if tag == "json":
            json_blocks.append(body)
        elif tag == "":
            unlabeled_blocks.append(body)

    last_err: JsonParseError | None = None
    for block in (*json_blocks, *unlabeled_blocks):
        snippet = block.strip()
        if not snippet:
            continue
        if not snippet.startswith("{"):
            snippet = _extract_outermost_braces(snippet)
        if not snippet:
            continue
        try:
            return _loads_dict_bounded(snippet)
        except JsonParseError as err:
            last_err = err

    # 3. Fallback: outermost {...} embedded in prose (only when no fenced blocks were present)
    if not json_blocks and not unlabeled_blocks:
        braced = _extract_outermost_braces(text)
        if braced:
            return _loads_dict_bounded(braced)

    if last_err is not None:
        raise last_err

    # Detect non-object JSON like `[1, 2, 3]`
    try:
        parsed_any = json.loads(text, parse_constant=_reject_constant)
        if not isinstance(parsed_any, dict):
            raise JsonParseError(f"响应顶层必须是 JSON 对象（dict），实际为 {type(parsed_any).__name__}")
    except JsonParseError:
        raise
    except Exception:
        pass

    raise JsonParseError("模型返回中未找到合法 JSON 对象")
