"""System Reminder injection and oversized tool-result placeholders."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.messages.utils import convert_to_openai_messages
from pydantic import Field

from app.chat.artifacts import public_tool_artifact, validate_message_artifacts
from app.chat.prompts import MAIN_AGENT_SYSTEM, main_agent_messages
from app.chat.react_graph import build_main_agent_graph
from app.chat.reminders import (
    append_status_reminder,
    collect_agent_status,
    load_amap_budget,
    model_messages_with_stable_prefix,
    render_system_reminder,
    should_inject_reminder,
)
from app.chat.service import ChatService
from app.chat.tool_results import compact_tool_message, read_stored_tool_result
from app.chat.tool_service import MainAgentToolService
from app.chat.tools import build_main_agent_tools
from app.core.database import get_conn, init_db
from app.core.memory import save_itinerary
from app.runtime.manager import RunManager
from app.runtime.repositories import ConversationRepository
from app.runtime.worker import GraphRuntimeWorker
from tests.test_main_agent_tools import ToolCapableFakeModel


class RecordingModel(ToolCapableFakeModel):
    seen: list = Field(default_factory=list)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def _tool(name: str, payload: dict, call_id: str) -> ToolMessage:
    return ToolMessage(
        content=json.dumps(payload, ensure_ascii=False),
        tool_call_id=call_id,
        name=name,
    )


def _context() -> dict:
    return {
        "profile_revision": 3,
        "profile_snapshot": [{"id": "m1", "category": "travel_pace", "value_text": "慢节奏"}],
        "conversation_summary": {"topic": "南京"},
        "history": [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "在的"},
        ],
        "current_message": "帮我看看行程",
    }


def _assert_stable_head(first: list, later: list) -> None:
    assert first[0].type == "system"
    assert later[0].type == "system"
    assert later[0].content == first[0].content == MAIN_AGENT_SYSTEM
    assert first[1].name == "frozen_travel_memory"
    assert later[1].name == "frozen_travel_memory"
    assert later[1].content == first[1].content
    for message in (first[0], first[1], later[0], later[1]):
        assert getattr(message, "name", None) != "system_reminder"
        assert "工具调用：共" not in message.content
        assert "剩余额度：" not in message.content


def test_quiet_turn_keeps_prefix_and_skips_reminder():
    messages = main_agent_messages(_context())
    status = collect_agent_status(messages, amap_report=None)
    assert status.tool_calls == 0
    assert not should_inject_reminder(status)
    view = model_messages_with_stable_prefix(MAIN_AGENT_SYSTEM, messages, status)
    assert view[0].content == MAIN_AGENT_SYSTEM
    assert view[1] is messages[0]
    assert view[1].name == "frozen_travel_memory"
    assert all(view[i + 1] is messages[i] for i in range(len(messages)))
    assert all(getattr(item, "name", None) != "system_reminder" for item in view)


def test_long_loop_appends_reminder_without_moving_prefix():
    messages = main_agent_messages(_context())
    loop = [
        *messages,
        _tool("get_planning_context", {"today": "2026-11-28", "missing_fields": []}, "c1"),
        _tool("update_current_brief", {"ok": True, "message": "旅行需求已更新。", "data": {}}, "c2"),
        _tool("get_planning_context", {"today": "2026-11-28", "missing_fields": ["start_date"]}, "c3"),
    ]
    quiet = collect_agent_status(messages, amap_report=None)
    loud = collect_agent_status(loop, amap_report=None)
    assert loud.tool_calls == 3
    assert should_inject_reminder(loud)
    assert not should_inject_reminder(loud, previous=loud)
    assert should_inject_reminder(replace(loud, tool_calls=loud.tool_calls + 1), previous=loud)

    before = model_messages_with_stable_prefix(MAIN_AGENT_SYSTEM, messages, quiet)
    after = model_messages_with_stable_prefix(MAIN_AGENT_SYSTEM, loop, loud)
    _assert_stable_head(before, after)
    assert after[1] is loop[0]
    reminder = after[-1]
    assert reminder.name == "system_reminder"
    assert reminder.content.startswith("System Reminder")
    assert "工具调用：共 3 次" in reminder.content
    assert "get_planning_context×2" in reminder.content
    assert "update_current_brief×1" in reminder.content
    assert "剩余额度：高德联网预算：当前未单独计数" in reminder.content
    assert "任务进度：" in reminder.content
    assert "当前简报已更新" in reminder.content
    assert "当前简报仍缺：start_date" in reminder.content
    assert "待确认 / 等待用户：" in reminder.content
    assert reminder is not after[0]
    updated = append_status_reminder(loop, loud)
    assert updated[:-1] == list(loop)
    assert all(updated[i] is loop[i] for i in range(len(loop)))


def test_pending_confirmation_and_budget_inject_before_the_loop_is_long():
    waiting = _tool(
        "submit_current_brief",
        {
            "ok": False,
            "code": "required_input_received",
            "data": {"answer": "明天出发", "previous_missing_fields": ["start_date"]},
        },
        "wait-1",
    )
    status = collect_agent_status([waiting], amap_report=None)
    assert status.tool_calls == 1
    assert status.blocking_pending
    assert should_inject_reminder(status)
    assert not should_inject_reminder(status, previous=status)
    text = render_system_reminder(status)
    assert "待确认 / 等待用户：" in text
    assert "start_date" in text

    not_ready = collect_agent_status([
        _tool(
            "submit_current_brief",
            {"ok": False, "code": "brief_not_ready", "data": {"missing_fields": ["days"]}},
            "wait-2",
        )
    ], amap_report=None)
    assert not_ready.pending
    assert not not_ready.blocking_pending
    assert not should_inject_reminder(not_ready)

    running = _tool(
        "get_planning_context",
        {"active_runs": [{"id": "run-7", "status": "waiting_user", "kind": "chat"}]},
        "wait-3",
    )
    paused = collect_agent_status([running], amap_report=None)
    assert paused.blocking_pending
    assert "run-7" in render_system_reminder(paused)

    tight = collect_agent_status([], amap_report={
        "used": 9, "limit": 50, "remaining": 41, "cache_hits": 2,
        "unlimited": False, "phase_limit": 10,
    })
    assert tight.budget_critical
    assert tight.amap_remaining == 1
    assert should_inject_reminder(tight)
    assert "剩余 1/10" in render_system_reminder(tight)
    assert "缓存命中 2" in render_system_reminder(tight)
    assert not should_inject_reminder(tight, previous=tight)
    spent = collect_agent_status([], amap_report={
        "used": 10, "limit": 50, "remaining": 40, "cache_hits": 2,
        "unlimited": False, "phase_limit": 10,
    })
    assert should_inject_reminder(spent, previous=tight)


def test_untracked_budget_is_explicit_and_optional_counter_still_loads():
    assert load_amap_budget() is None
    previous = os.environ.get("AMAP_BUDGET_DB")
    unlimited = os.environ.get("AMAP_BUDGET_UNLIMITED")
    limit = os.environ.get("AMAP_BUDGET_LIMIT")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["AMAP_BUDGET_DB"] = str(Path(tmp) / "budget.sqlite")
            os.environ["AMAP_BUDGET_UNLIMITED"] = "0"
            os.environ["AMAP_BUDGET_LIMIT"] = "10"
            from app.core.amap_budget import reserve

            for _ in range(9):
                reserve("https://restapi.amap.com/v3/place/text?keywords=nanjing")
            loaded = load_amap_budget()
            assert loaded is not None
            assert loaded["remaining"] == 1
            assert loaded["limit"] == 10
            assert loaded["cache_hits"] == 0
    finally:
        if previous is None:
            os.environ.pop("AMAP_BUDGET_DB", None)
        else:
            os.environ["AMAP_BUDGET_DB"] = previous
        if unlimited is None:
            os.environ.pop("AMAP_BUDGET_UNLIMITED", None)
        else:
            os.environ["AMAP_BUDGET_UNLIMITED"] = unlimited
        if limit is None:
            os.environ.pop("AMAP_BUDGET_LIMIT", None)
        else:
            os.environ["AMAP_BUDGET_LIMIT"] = limit


def test_oversized_itinerary_result_becomes_a_rereadable_artifact():
    sentinel = "POI-BLOB-SENTINEL"
    body = "日" * 180 + sentinel + "乙" * 80
    card = {
        "type": "itinerary_collection",
        "title": "南京方案",
        "match_kind": "exact",
        "items": [{
            "itinerary_id": "it-1", "root_id": "it-1", "version": 1,
            "destination": "南京", "duration_days": 3,
            "start_date": None, "end_date": None, "created_at": "2026-01-01",
            "is_modified": False, "highlights": ["中山陵"],
        }],
    }
    original = ToolMessage(
        content=json.dumps({"summary": {"destination": "南京"}, "day": {"note": body}}, ensure_ascii=False),
        tool_call_id="call-day",
        name="get_saved_itinerary",
        artifact=card,
    )
    compacted = compact_tool_message(original, limit=160)
    assert compacted is not original
    assert sentinel not in compacted.content
    assert 'ref="call-day"' in compacted.content
    assert compacted.artifact["type"] == "stored_tool_result"
    assert sentinel in compacted.artifact["content"]
    assert public_tool_artifact(compacted.artifact) == card
    assert validate_message_artifacts([public_tool_artifact(compacted.artifact)])[0]["items"][0]["itinerary_id"] == "it-1"

    visible = convert_to_openai_messages([compacted])
    assert sentinel not in json.dumps(visible, ensure_ascii=False)
    reread = read_stored_tool_result([compacted], "call-day", offset=0, limit=1500)
    assert reread["ok"] is True
    assert sentinel in reread["content"]
    missing = read_stored_tool_result([compacted], "missing")
    assert missing["ok"] is False


class SystemReminderGraphTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "agent.db"
        init_db(self.db_path)
        with get_conn(self.db_path) as conn:
            conn.execute(
                "INSERT INTO users(id,username,password_hash,created_at) VALUES(?,?,?,?)",
                ("owner", "owner", "hash", "2026-01-01"),
            )
        self.manager = RunManager(self.db_path)
        self.service = ChatService(self.manager, self.db_path)
        self.conversations = ConversationRepository(self.db_path)
        self.conversation = self.conversations.create("owner", "南京")
        _message, self.run = await self.service.submit_message(
            "owner", self.conversation["id"], "帮我看看现在的旅行需求"
        )
        self.tools = MainAgentToolService(self.service, self.db_path)
        self._env: dict[str, str | None] = {}

    async def asyncTearDown(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _setenv(self, key: str, value: str) -> None:
        if key not in self._env:
            self._env[key] = os.environ.get(key)
        os.environ[key] = value

    def _worker(self, model: RecordingModel) -> GraphRuntimeWorker:
        return GraphRuntimeWorker(
            self.manager,
            build_main_agent_graph(build_main_agent_tools(self.tools), llm=model),
            self.service.react_chat_input,
            stream_messages=True,
            stream_tools=True,
            visible_nodes={"model"},
            context_builder=self.service.main_agent_context,
            finalizer=self.service.finalize_react_chat,
        )

    async def test_long_loop_injects_reminder_and_keeps_prefix(self):
        model = RecordingModel(responses=[
            *[
                AIMessage(content="", tool_calls=[{
                    "name": "get_planning_context", "args": {},
                    "id": f"call-{index}", "type": "tool_call",
                }])
                for index in range(3)
            ],
            AIMessage(content="还需要补充出发日期。"),
        ])
        await self._worker(model)(self.run, asyncio.Event())
        self.assertEqual(len(model.seen), 4)
        for earlier in model.seen[:3]:
            self.assertNotIn("system_reminder", [getattr(item, "name", None) for item in earlier])
        _assert_stable_head(model.seen[0], model.seen[3])
        reminder = model.seen[3][-1]
        self.assertEqual(reminder.name, "system_reminder")
        self.assertTrue(reminder.content.startswith("System Reminder"))
        self.assertIn("工具调用：共 3 次", reminder.content)
        self.assertIn("get_planning_context×3", reminder.content)
        self.assertIn("剩余额度：", reminder.content)
        self.assertIn("任务进度：", reminder.content)
        self.assertIn("待确认 / 等待用户：", reminder.content)
        self.assertEqual(model.seen[3][0].content, MAIN_AGENT_SYSTEM)
        messages = self.conversations.messages("owner", self.conversation["id"])
        self.assertEqual(messages[-1]["content"], "还需要补充出发日期。")
        self.assertNotIn("System Reminder", messages[-1]["content"])

    async def test_low_amap_budget_injects_on_a_short_loop(self):
        self._setenv("AMAP_BUDGET_DB", str(Path(self.tmp.name) / "budget.sqlite"))
        self._setenv("AMAP_BUDGET_UNLIMITED", "0")
        self._setenv("AMAP_BUDGET_LIMIT", "10")
        from app.core.amap_budget import reserve

        for _ in range(9):
            reserve("https://restapi.amap.com/v3/place/text?keywords=nanjing")
        model = RecordingModel(responses=[
            AIMessage(content="", tool_calls=[{
                "name": "get_planning_context", "args": {},
                "id": "call-context", "type": "tool_call",
            }]),
            AIMessage(content="预算不多，我先不继续检索。"),
        ])
        await self._worker(model)(self.run, asyncio.Event())
        self.assertGreaterEqual(len(model.seen), 2)
        _assert_stable_head(model.seen[0], model.seen[1])
        self.assertEqual(model.seen[0][-1].name, "system_reminder")
        self.assertIn("剩余 1/10", model.seen[0][-1].content)
        self.assertIn("工具调用：共 0 次", model.seen[0][-1].content)
        self.assertIn("工具调用：共 1 次", model.seen[1][-1].content)
        self.assertIn("剩余 1/10", model.seen[1][-1].content)

    async def test_oversized_poi_result_is_placeholder_and_can_be_reread(self):
        sentinel = "POI-BLOB-SENTINEL"
        plan = {
            "destination": "南京",
            "start_date": "2026-10-01",
            "end_date": "2026-10-03",
            "days": [{
                "day": 1,
                "activities": [{"name": "中山陵", "note": ("日" * 240) + sentinel + ("乙" * 80)}],
            }],
        }
        with get_conn(self.db_path) as conn:
            itinerary_id = save_itinerary("owner", plan, "南京3日游", conn)
        self._setenv("CHAT_TOOL_RESULT_MAX_CHARS", "180")
        model = RecordingModel(responses=[
            AIMessage(content="", tool_calls=[{
                "name": "get_saved_itinerary",
                "args": {"itinerary_id": itinerary_id, "day": 1},
                "id": "call-day",
                "type": "tool_call",
            }]),
            AIMessage(content="", tool_calls=[{
                "name": "read_stored_tool_result",
                "args": {"ref": "call-day", "offset": 0, "limit": 1500},
                "id": "call-read",
                "type": "tool_call",
            }]),
            AIMessage(content="第一天可以看中山陵。"),
        ])
        await self._worker(model)(self.run, asyncio.Event())
        self.assertEqual(len(model.seen), 3)
        _assert_stable_head(model.seen[0], model.seen[2])
        placeholder = next(
            item for item in model.seen[1]
            if getattr(item, "type", None) == "tool" and item.tool_call_id == "call-day"
        )
        self.assertNotIn(sentinel, placeholder.content)
        self.assertIn('ref="call-day"', placeholder.content)
        self.assertIn(sentinel, placeholder.artifact["content"])
        provider_view = json.dumps(convert_to_openai_messages([placeholder]), ensure_ascii=False)
        self.assertNotIn(sentinel, provider_view)
        reread = next(
            item for item in model.seen[2]
            if getattr(item, "type", None) == "tool" and item.tool_call_id == "call-read"
        )
        self.assertIn(sentinel, reread.content)
        messages = self.conversations.messages("owner", self.conversation["id"])
        self.assertEqual(messages[-1]["content"], "第一天可以看中山陵。")
        self.assertNotIn(sentinel, json.dumps(messages[-1], ensure_ascii=False))

    async def test_stored_tool_body_is_not_persisted_as_a_message_artifact(self):
        card = {
            "type": "itinerary_collection", "title": "南京方案", "match_kind": "exact",
            "items": [{
                "itinerary_id": "it-1", "root_id": "it-1", "version": 1,
                "destination": "南京", "duration_days": 3,
                "start_date": None, "end_date": None, "created_at": "2026-01-01",
                "is_modified": False, "highlights": ["中山陵"],
            }],
        }
        blob = "POI-BLOB-SENTINEL" + ("景" * 50)
        stored = compact_tool_message(
            ToolMessage(
                content=blob,
                tool_call_id="call-blob",
                name="get_saved_itinerary",
                artifact=card,
            ),
            limit=10,
        )
        await self.service.finalize_react_chat(
            self.run,
            {"messages": [stored, AIMessage(content="找到了保存的方案。")]},
            "",
        )
        rows = self.conversations.messages("owner", self.conversation["id"])
        self.assertEqual(rows[-1]["artifacts"], validate_message_artifacts([card]))
        self.assertNotIn(blob, json.dumps(rows[-1], ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
