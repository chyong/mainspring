"""T10-5 todo 清单:状态迁移 / 事件流快照 / deps 不变量 / 缺清单的错误回填。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mainspring.agent import Agent
from mainspring.model import ModelSettings, TestModel
from mainspring.runner import Runner
from mainspring.types import Message, ModelResponse, RunEvent, ToolCall, Usage
from mainspring_coding_tools import TodoBindingHook, TodoBoard, build_todo_tools

SNAPSHOTS = Path(__file__).parent / "fixtures" / "coding_tools"


class ListSink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, name: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == name]


def _calls(*specs: tuple[str, str, dict[str, Any]]) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(id=call_id, name=name, arguments=json.dumps(args, ensure_ascii=False))
                for call_id, name, args in specs
            ],
        ),
        usage=Usage(),
        finish_reason="tool_calls",
    )


def _agent(model: TestModel) -> Agent:
    return Agent(
        name="coding",
        instructions="编码助手",
        model=model,
        tools=build_todo_tools(),
        hooks=[TodoBindingHook()],
        model_settings=ModelSettings(parallel_tool_calls=False),
    )


def _tool_payload(event: RunEvent) -> dict[str, Any]:
    content = event.payload["result"]["content"]
    return json.loads(content.removeprefix("<tool_result>").removesuffix("</tool_result>").strip())


def test_illegal_transitions_are_rejected() -> None:
    """跳级 / 倒退 / 重复 / 不存在的 id 全拒绝,合法单向迁移成功。"""
    board = TodoBoard()
    board.add("读代码")
    with pytest.raises(ValueError, match="非法状态迁移"):
        board.transition("t1", "completed")  # 跳级
    with pytest.raises(ValueError, match="不存在"):
        board.transition("t99", "in_progress")
    assert board.transition("t1", "in_progress").status == "in_progress"
    with pytest.raises(ValueError, match="非法状态迁移"):
        board.transition("t1", "pending")  # 倒退
    assert board.transition("t1", "completed").status == "completed"
    with pytest.raises(ValueError, match="非法状态迁移"):
        board.transition("t1", "completed")  # 终态重复
    with pytest.raises(ValueError, match="不能为空"):
        board.add("  ")


async def test_event_stream_exposes_todo_changes() -> None:
    """清单变更经既有 tool_call 事件 + 结构化 payload 落事件流,与黄金快照对齐。"""
    board = TodoBoard()
    model = TestModel(
        [
            _calls(("c1", "todo_add", {"title": "读代码"})),
            _calls(("c2", "todo_update", {"id": "t1", "status": "in_progress"})),
            _calls(("c3", "todo_list", {})),
            "全部完成",
        ]
    )
    sink = ListSink()
    result = await Runner(sink=sink).run(_agent(model), "按步骤做事", deps=board)
    assert result.status == "finished"
    model.assert_exhausted()

    stream = [
        {"name": event.payload["name"], "payload": _tool_payload(event)}
        for event in sink.of_type("tool_call")
    ]
    golden = json.loads((SNAPSHOTS / "todo_events.json").read_text(encoding="utf-8"))
    assert stream == golden, "清单变更事件形状漂移:T12-4 进度面板须联动评审"
    assert [item["status"] for item in board.snapshot()] == ["in_progress"]


async def test_board_stays_in_deps_not_in_model_context_or_snapshot() -> None:
    """deps 里的清单本体不进 system 常量区、不随快照持久化泄漏。"""
    board = TodoBoard()
    model = TestModel([_calls(("c1", "todo_add", {"title": "可见任务"})), "完成"])
    runner = Runner(sink=ListSink())
    result = await runner.run(_agent(model), "做事", deps=board)
    board.add("仅存在于 deps 的私密条目")  # 未经工具 => 只应活在 deps 里

    snapshot = await runner.checkpoint.load_run(result.run_id)
    assert snapshot is not None
    assert "仅存在于 deps 的私密条目" not in snapshot.model_dump_json()
    system_texts = [m.text_content() for m in model.last_call.messages if m.role == "system"]
    assert all("私密条目" not in text for text in system_texts)
    assert all("可见任务" not in text for text in system_texts)  # 未注入 system 常量区
    # 工具结果里可见是设计使然:那是前端 / 模型读取清单的通道
    tool_messages = [m.text_content() for m in model.last_call.messages if m.role == "tool"]
    assert any("可见任务" in text for text in tool_messages)


async def test_missing_board_is_a_recoverable_tool_error() -> None:
    """未注入 deps 时工具回填可自愈的 is_error,不炸 run、不静默建全局清单。"""
    model = TestModel([_calls(("c1", "todo_list", {})), "改为直接回答"])
    sink = ListSink()
    result = await Runner(sink=sink).run(_agent(model), "做事", deps=None)
    assert result.status == "finished"
    events = sink.of_type("tool_call")
    assert events[0].payload["result"]["is_error"] is True
    assert "未绑定 TodoBoard" in events[0].payload["result"]["content"]


def test_todo_schemas_are_strict() -> None:
    """三工具 schema 全 required + additionalProperties=False;status 是枚举。"""
    for instance in build_todo_tools():
        parameters = instance.spec.parameters
        assert parameters["additionalProperties"] is False
        assert set(parameters["required"]) == set(parameters["properties"])
    update = next(item for item in build_todo_tools() if item.spec.name == "todo_update")
    assert update.spec.parameters["properties"]["status"]["enum"] == [
        "pending",
        "in_progress",
        "completed",
    ]
