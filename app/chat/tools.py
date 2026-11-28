"""LangChain tool definitions for the owner-scoped FloatTrip main Agent."""

from __future__ import annotations

import json
from typing import Literal

from langchain.tools import ToolRuntime, tool

from app.chat.models import MainAgentContext, PlanningBriefPatch
from app.chat.tool_results import read_stored_tool_result as read_stored_payload
from app.chat.tool_service import MainAgentToolService


TOOL_PRESENTATION = {
    "get_travel_memory": ("memory_lookup", "正在查看你的旅行偏好"),
    "get_planning_context": ("planning_context", "正在核对当前旅行需求"),
    "find_saved_itineraries": ("itinerary_search", "正在查找保存的旅行方案"),
    "get_saved_itinerary": ("itinerary_read", "正在读取旅行方案"),
    "update_current_brief": ("brief_update", "正在整理旅行需求"),
    "submit_current_brief": ("planning_submit", "正在生成完整行程"),
    "start_revision": ("revision_start", "正在调整行程"),
    "control_run": ("run_control", "正在更新任务状态"),
}


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _safe_error(exc: Exception) -> str:
    if isinstance(exc, ValueError):
        return _json({"ok": False, "code": "invalid_request", "message": "查询条件不符合要求，请调整后重试。"})
    return _json({"ok": False, "code": "resource_unavailable", "message": "请求的旅行信息不可用。"})


def _progress(runtime: object, name: str, stage: str) -> None:
    writer = getattr(runtime, "stream_writer", None)
    if not callable(writer):
        return
    activity_type, label = TOOL_PRESENTATION[name]
    writer({
        "kind": "agent.activity.progress",
        "activity_id": f"tool:{getattr(runtime, 'tool_call_id', '')}",
        "activity_type": activity_type,
        "label": label,
        "stage": stage,
        "stats": {},
    })


def build_main_agent_tools(service: MainAgentToolService):
    """Build the fixed, identity-free public tool definitions."""

    @tool
    def get_travel_memory(
        categories: list[str] | None = None,
        destination: str | None = None,
        companion: str | None = None,
        polarities: list[Literal["prefer", "avoid", "require", "fact"]] | None = None,
        include_provenance: bool = False,
        limit: int = 20,
        *,
        runtime: ToolRuntime[MainAgentContext],
    ) -> str:
        """读取本会话冻结的 active 长期旅行记忆。回答偏好、旅行者特点、去过哪里时使用；去过哪里只看 destination_history。"""
        _progress(runtime, "get_travel_memory", "reading")
        try:
            return _json(service.get_travel_memory(
                runtime.context, categories=categories, destination=destination,
                companion=companion, polarities=polarities,
                include_provenance=include_provenance, limit=limit,
            ))
        except Exception as exc:
            return _safe_error(exc)

    @tool
    def get_planning_context(*, runtime: ToolRuntime[MainAgentContext]) -> str:
        """读取今天、时区、当前 Brief、缺失字段、活动任务和显式绑定目标；涉及相对日期或当前规划状态时使用。"""
        _progress(runtime, "get_planning_context", "reading")
        try:
            return _json(service.get_planning_context(runtime.context))
        except Exception as exc:
            return _safe_error(exc)

    @tool(response_format="content_and_artifact")
    def find_saved_itineraries(
        destination: str | None = None,
        duration_days: int | None = None,
        travel_start_from: str | None = None,
        travel_start_to: str | None = None,
        include_revisions: bool = False,
        limit: int = 5,
        *,
        runtime: ToolRuntime[MainAgentContext],
    ) -> tuple[str, dict | None]:
        """查询当前用户保存的旅行方案。用户说“找出某地几日游方案”时使用，默认每组只返回最新版。"""
        _progress(runtime, "find_saved_itineraries", "searching")
        try:
            content, artifact = service.find_saved_itineraries(
                runtime.context, destination=destination, duration_days=duration_days,
                travel_start_from=travel_start_from, travel_start_to=travel_start_to,
                include_revisions=include_revisions, limit=limit,
            )
            return _json(content), artifact
        except Exception as exc:
            return _safe_error(exc), None

    @tool
    def get_saved_itinerary(
        itinerary_id: str,
        day: int | None = None,
        *,
        runtime: ToolRuntime[MainAgentContext],
    ) -> str:
        """读取一个已保存方案的摘要，或只读取指定天。不要用它把完整多日方案塞入上下文。"""
        _progress(runtime, "get_saved_itinerary", "reading")
        try:
            return _json(service.get_saved_itinerary(runtime.context, itinerary_id, day))
        except Exception as exc:
            return _safe_error(exc)

    @tool
    async def update_current_brief(
        patch: PlanningBriefPatch,
        *,
        runtime: ToolRuntime[MainAgentContext],
    ) -> str:
        """把用户本轮明确提供或纠正的旅行字段更新到当前唯一 Brief；普通规划补充可直接执行。"""
        _progress(runtime, "update_current_brief", "validating")
        result = await service.update_current_brief(
            runtime.context, patch.model_dump(exclude_none=True, exclude_unset=True)
        )
        return _json(result.model_dump(mode="json"))

    @tool
    async def submit_current_brief(*, runtime: ToolRuntime[MainAgentContext]) -> str:
        """仅当用户明确要求生成方案时调用；在当前 Chat Run 内执行 Planner task，并持续产生内部进度事件。"""
        _progress(runtime, "submit_current_brief", "submitting")
        return _json((await service.submit_current_brief(runtime.context)).model_dump(mode="json"))

    @tool
    async def start_revision(
        itinerary_id: str,
        modification_notes: str,
        *,
        runtime: ToolRuntime[MainAgentContext],
    ) -> str:
        """仅当用户明确要求修改唯一方案时调用；在当前 Chat Run 内执行 Revision task。"""
        _progress(runtime, "start_revision", "creating")
        return _json((await service.start_revision(
            runtime.context, itinerary_id, modification_notes
        )).model_dump(mode="json"))

    @tool
    async def control_run(
        run_id: str,
        action: Literal["cancel", "retry"],
        *,
        runtime: ToolRuntime[MainAgentContext],
    ) -> str:
        """停止或重试当前用户的任务。cancel 只在当前消息明确要求取消且目标唯一时调用。"""
        _progress(runtime, "control_run", "updating")
        return _json((await service.control_run(
            runtime.context, run_id, action
        )).model_dump(mode="json"))

    @tool
    def read_stored_tool_result(
        ref: str,
        offset: int = 0,
        limit: int = 1500,
        *,
        runtime: ToolRuntime[MainAgentContext],
    ) -> str:
        """按引用重读被压缩的 POI 或行程工具结果片段。ref 只来自 stored_tool_result 占位符，不要猜测。"""
        state = getattr(runtime, "state", None) or {}
        messages = state.get("messages") if isinstance(state, dict) else []
        return _json(read_stored_payload(
            list(messages or []), ref, offset=offset, limit=limit,
        ))

    return [
        get_travel_memory, get_planning_context, find_saved_itineraries,
        get_saved_itinerary, update_current_brief, submit_current_brief,
        start_revision, control_run, read_stored_tool_result,
    ]
