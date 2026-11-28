"""ReAct middleware: status reminders and oversized tool-result placeholders."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import ToolMessage

from app.chat.reminders import append_status_reminder, collect_agent_status, load_amap_budget
from app.chat.tool_results import compact_tool_message


class MainAgentLoopMiddleware(AgentMiddleware):
    """Keep the stable prompt head intact while adding loop status and short tool refs."""

    def _with_reminder(self, request: ModelRequest) -> ModelRequest:
        status = collect_agent_status(
            request.messages,
            amap_report=load_amap_budget(),
        )
        updated = append_status_reminder(request.messages, status)
        if len(updated) == len(request.messages):
            return request
        # Do not touch request.system_message. Identity and standing instructions
        # stay the first bytes of the provider prompt.
        return request.override(messages=updated)

    @staticmethod
    def _compact(result: Any) -> Any:
        if isinstance(result, ToolMessage):
            return compact_tool_message(result)
        return result

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        return handler(self._with_reminder(request))

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        return await handler(self._with_reminder(request))

    def wrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        return self._compact(handler(request))

    async def awrap_tool_call(
        self,
        request: Any,
        handler: Callable[[Any], Awaitable[Any]],
    ) -> Any:
        return self._compact(await handler(request))
