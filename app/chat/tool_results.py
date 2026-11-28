"""Store oversized POI and itinerary tool outputs outside the model context."""

from __future__ import annotations

import os
from typing import Any

from langchain_core.messages import ToolMessage


STORED_TOOL_RESULT = "stored_tool_result"
_READ_TOOL = "read_stored_tool_result"


def tool_result_max_chars() -> int:
    raw = os.getenv("CHAT_TOOL_RESULT_MAX_CHARS", "4000")
    try:
        return max(1, int(raw))
    except ValueError:
        return 4000


def message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return str(content or "")


def tool_result_text(message: Any) -> str:
    """Return the full tool output, including text replaced by a placeholder."""
    artifact = getattr(message, "artifact", None)
    if isinstance(artifact, dict) and artifact.get("type") == STORED_TOOL_RESULT:
        return str(artifact.get("content") or "")
    return message_text(getattr(message, "content", ""))


def _public_artifact(artifact: Any) -> dict[str, Any] | None:
    if isinstance(artifact, dict) and artifact.get("type") == "itinerary_collection":
        return artifact
    return None


def compact_tool_message(message: ToolMessage, *, limit: int | None = None) -> ToolMessage:
    """Replace an oversized tool result with a short reference to its stored artifact.

    Public itinerary cards stay nested on the artifact so the chat UI can still
    render them. The model only sees the placeholder and can page the body back
    with ``read_stored_tool_result``.
    """
    if message.name == _READ_TOOL:
        return message
    text = message_text(message.content)
    if text.startswith("[stored_tool_result "):
        return message
    max_chars = tool_result_max_chars() if limit is None else limit
    if len(text) <= max_chars:
        return message
    ref = str(message.tool_call_id or "tool-result")
    tool_name = str(message.name or "")
    preview = " ".join(text[:120].split())
    placeholder = (
        f'[stored_tool_result ref="{ref}" tool="{tool_name}" chars={len(text)}]\n'
        "完整 POI / 行程工具结果已存为工件，不在上下文中展开。"
        f'需要时调用 read_stored_tool_result，ref="{ref}"。\n'
        f"开头摘要：{preview}"
    )
    stored: dict[str, Any] = {
        "type": STORED_TOOL_RESULT,
        "ref": ref,
        "tool": tool_name,
        "char_count": len(text),
        "content": text,
    }
    public = _public_artifact(message.artifact)
    if public is not None:
        stored["public"] = public
    return message.model_copy(update={"content": placeholder, "artifact": stored})


def read_stored_tool_result(
    messages: list[Any],
    ref: str,
    *,
    offset: int = 0,
    limit: int = 1500,
) -> dict[str, Any]:
    """Return one bounded slice of a stored tool result from the current run."""
    wanted = str(ref or "").strip()
    start = max(0, int(offset))
    size = max(1, min(int(limit), 2000))
    if not wanted:
        return {"ok": False, "code": "not_found", "message": "没有找到对应的工具结果。"}
    for message in reversed(messages):
        artifact = getattr(message, "artifact", None)
        if not isinstance(artifact, dict) or artifact.get("type") != STORED_TOOL_RESULT:
            continue
        if str(artifact.get("ref") or "") != wanted:
            continue
        content = str(artifact.get("content") or "")
        chunk = content[start:start + size]
        return {
            "ok": True,
            "ref": wanted,
            "tool": artifact.get("tool") or "",
            "offset": start,
            "char_count": len(content),
            "content": chunk,
            "has_more": start + size < len(content),
        }
    return {"ok": False, "code": "not_found", "message": "没有找到对应的工具结果。"}
