"""Ephemeral System Reminder for the default ReAct loop.

The reminder is appended after the existing messages. It must not rewrite the
stable system prompt or the frozen-memory prefix, so provider prefix caches can
keep reusing that head of the prompt.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Sequence

from langchain_core.messages import HumanMessage, SystemMessage


def reminder_min_tool_calls() -> int:
    """Tool-call count at which a loop is long enough to need a status reminder."""
    raw = os.getenv("CHAT_REMINDER_MIN_TOOL_CALLS", "3")
    try:
        return max(1, int(raw))
    except ValueError:
        return 3


def amap_budget_view(report: dict[str, Any] | None) -> dict[str, Any] | None:
    """Normalize ``amap_budget.status()`` to the cap ``reserve()`` actually enforces."""
    if not report:
        return None
    used = int(report.get("used") or 0)
    hits = int(report.get("cache_hits") or 0)
    if report.get("unlimited"):
        return {
            "unlimited": True,
            "used": used,
            "remaining": None,
            "limit": None,
            "cache_hits": hits,
        }
    if report.get("phase_limit") is not None:
        cap: int | None = int(report["phase_limit"])
    elif report.get("limit") is not None:
        cap = int(report["limit"])
    else:
        cap = None
    remaining = None if cap is None else max(0, cap - used)
    return {
        "unlimited": False,
        "used": used,
        "remaining": remaining,
        "limit": cap,
        "cache_hits": hits,
    }


def load_amap_budget() -> dict[str, Any] | None:
    """Return the tracked Amap budget, or None when this process is not counting."""
    try:
        from app.core.amap_budget import status

        report = status()
    except Exception:
        return None
    if not isinstance(report, dict):
        return None
    return amap_budget_view(report)


def budget_is_critical(view: dict[str, Any] | None) -> bool:
    if not view or view.get("unlimited"):
        return False
    remaining = view.get("remaining")
    limit = view.get("limit")
    if remaining is None or not limit:
        return False
    return int(remaining) <= max(1, int(int(limit) * 0.2))


@dataclass(frozen=True)
class AgentStatus:
    """Status snapshot rendered into a System Reminder."""

    tool_calls: int
    tool_counts: tuple[tuple[str, int], ...]
    amap: dict[str, Any] | None
    progress: tuple[str, ...]
    pending: tuple[str, ...]
    blocking_pending: bool
    budget_critical: bool

    @property
    def amap_remaining(self) -> int | None:
        if not self.amap or self.amap.get("unlimited"):
            return None
        remaining = self.amap.get("remaining")
        return None if remaining is None else int(remaining)


def _message_text(content: Any) -> str:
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


def _tool_payload_text(message: Any) -> str:
    artifact = getattr(message, "artifact", None)
    if isinstance(artifact, dict) and artifact.get("type") == "stored_tool_result":
        return str(artifact.get("content") or "")
    return _message_text(getattr(message, "content", ""))


def _payload(message: Any) -> dict[str, Any]:
    raw = _tool_payload_text(message).strip()
    if not raw or raw.startswith("[stored_tool_result "):
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _tool_name(message: Any) -> str:
    name = getattr(message, "name", None) or ""
    artifact = getattr(message, "artifact", None)
    if not name and isinstance(artifact, dict):
        name = str(artifact.get("tool") or "")
    return name or "tool"


def _extend_unique(target: list[str], items: list[str]) -> None:
    for item in items:
        if item and item not in target:
            target.append(item)


def _inspect_payload(name: str, payload: dict[str, Any]) -> tuple[list[str], list[str], bool]:
    progress: list[str] = []
    pending: list[str] = []
    blocking = False
    code = str(payload.get("code") or "")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}

    if name == "update_current_brief" and payload.get("ok") is True:
        progress.append("当前简报已更新")
    if name == "submit_current_brief" and payload.get("ok") is True and data.get("itinerary_id"):
        progress.append("规划任务已完成")
    elif name == "submit_current_brief" and code == "required_input_received":
        fields = [str(item) for item in data.get("previous_missing_fields") or []][:6]
        detail = f"（{'、'.join(fields)}）" if fields else ""
        pending.append(f"规划已暂停，等待把用户补充写入简报{detail}")
        blocking = True
    elif name == "submit_current_brief" and code == "brief_not_ready":
        fields = [str(item) for item in data.get("missing_fields") or []][:6]
        pending.append("需求尚未齐" + (f"：{'、'.join(fields)}" if fields else ""))
    if name == "start_revision" and payload.get("ok") is True and data.get("itinerary_id"):
        progress.append("修改任务已完成")
    if name == "get_planning_context":
        brief = payload.get("planning_brief")
        if isinstance(brief, dict) and brief.get("status"):
            progress.append(f"当前简报状态为 {brief['status']}")
        missing = [str(item) for item in payload.get("missing_fields") or []][:6]
        if missing:
            progress.append("当前简报仍缺：" + "、".join(missing))
    if name == "find_saved_itineraries" and isinstance(payload.get("count"), int):
        progress.append(f"已查找保存方案 {payload['count']} 条")
    if name == "get_saved_itinerary" and payload.get("summary"):
        progress.append("已读取行程摘要")
    if name == "get_travel_memory" and isinstance(payload.get("count"), int):
        progress.append(f"已读取旅行记忆 {payload['count']} 条")

    for run in payload.get("active_runs") or []:
        if isinstance(run, dict) and run.get("status") == "waiting_user":
            pending.append(f"任务 {run.get('id')} 正在等待用户回复")
            blocking = True
    return progress, pending, blocking


def collect_agent_status(
    messages: Sequence[Any],
    *,
    amap_report: dict[str, Any] | None = None,
) -> AgentStatus:
    """Summarize the current ReAct loop without reading user-visible transcripts."""
    counts: dict[str, int] = {}
    progress: list[str] = []
    pending: list[str] = []
    blocking = False
    last_name = ""
    for message in messages:
        if getattr(message, "type", None) != "tool":
            continue
        name = _tool_name(message)
        last_name = name
        counts[name] = counts.get(name, 0) + 1
        item_progress, item_pending, item_blocking = _inspect_payload(name, _payload(message))
        _extend_unique(progress, item_progress)
        _extend_unique(pending, item_pending)
        blocking = blocking or item_blocking
    if last_name:
        _extend_unique(progress, [f"最近工具：{last_name}"])
    view = amap_budget_view(amap_report)
    ordered_counts = tuple(sorted(counts.items()))
    return AgentStatus(
        tool_calls=sum(counts.values()),
        tool_counts=ordered_counts,
        amap=view,
        progress=tuple(progress[:8]),
        pending=tuple(pending[:8]),
        blocking_pending=blocking,
        budget_critical=budget_is_critical(view),
    )


def should_inject_reminder(
    status: AgentStatus,
    *,
    previous: AgentStatus | None = None,
) -> bool:
    """Inject on a long loop, or when budget / waiting state newly needs attention.

    A reminder is not persisted in the checkpoint. Callers that already showed
    the same snapshot pass ``previous`` so an unchanged short turn stays quiet.
    A long loop still refreshes the reminder when the tool-call count changes,
    because the model would otherwise lose the tail summary on the next call.
    """
    long_loop = status.tool_calls >= reminder_min_tool_calls()
    needs_attention = status.blocking_pending or status.budget_critical
    if not long_loop and not needs_attention:
        return False
    if previous is None:
        return True
    if long_loop and status.tool_calls != previous.tool_calls:
        return True
    if status.pending != previous.pending or status.budget_critical != previous.budget_critical:
        return True
    if status.amap_remaining != previous.amap_remaining and (long_loop or needs_attention):
        return True
    if status.progress != previous.progress and (long_loop or needs_attention):
        return True
    return False


def _format_tool_calls(status: AgentStatus) -> str:
    if not status.tool_counts:
        return f"共 {status.tool_calls} 次"
    detail = "、".join(f"{name}×{count}" for name, count in status.tool_counts)
    return f"共 {status.tool_calls} 次（{detail}）"


def _format_budget(view: dict[str, Any] | None) -> str:
    if not view:
        return "高德联网预算：当前未单独计数"
    hits = int(view.get("cache_hits") or 0)
    used = int(view.get("used") or 0)
    if view.get("unlimited"):
        return f"高德联网预算：不限额（已用 {used}，缓存命中 {hits}）"
    return (
        f"高德联网预算：剩余 {view.get('remaining')}/{view.get('limit')}"
        f"（已用 {used}，缓存命中 {hits}）"
    )


def render_system_reminder(status: AgentStatus) -> str:
    """Render the four status fields the model should keep in view."""
    progress = "\n".join(f"- {line}" for line in status.progress) or "- 尚无需要汇报的进展"
    pending = "\n".join(f"- {line}" for line in status.pending) or "- 无"
    return (
        "System Reminder\n"
        "这是系统插入的状态摘要，不是用户的新消息。不要向用户复述、引用或解释本提醒。\n"
        f"工具调用：{_format_tool_calls(status)}\n"
        f"剩余额度：{_format_budget(status.amap)}\n"
        f"任务进度：\n{progress}\n"
        f"待确认 / 等待用户：\n{pending}"
    )


def append_status_reminder(messages: Sequence[Any], status: AgentStatus) -> list[Any]:
    """Append a reminder without copying or reordering the existing prefix."""
    if not should_inject_reminder(status):
        return list(messages)
    # Keep this out of SystemMessage. Some providers fold every system message
    # into the prefix, which would change the cached head on each status update.
    reminder = HumanMessage(
        content=render_system_reminder(status),
        name="system_reminder",
    )
    return [*messages, reminder]


def model_messages_with_stable_prefix(
    system_prompt: str,
    messages: Sequence[Any],
    status: AgentStatus,
) -> list[Any]:
    """Full model view: identity and standing instructions, then data, then reminder."""
    return [
        SystemMessage(content=system_prompt),
        *append_status_reminder(messages, status),
    ]
