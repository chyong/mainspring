"""T10-3 写操作工具组:diff payload 快照 / 错误路径 / HITL 挂起→批准链路。

全程零 API key:TestModel 脚本驱动 Runner,Hook 走 core 的 pre_tool_use 三态裁决。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mainspring.agent import Agent
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring.types import Message, ModelResponse, RunEvent, ToolCall, Usage
from mainspring_coding_tools import ApprovalHook, SafetyPolicy, build_write_tools
from mainspring_coding_tools.files import edit_payload, write_payload

SNAPSHOTS = Path(__file__).parent / "fixtures" / "coding_tools"


class ListSink:
    """收集事件,断言挂起 / 恢复的事件链(与 tests/test_hitl.py 同款)。"""

    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def types(self) -> list[str]:
        return [event.type for event in self.events]


def _snapshot(name: str, payload: dict[str, Any]) -> None:
    golden = json.loads((SNAPSHOTS / name).read_text(encoding="utf-8"))
    assert payload == golden, f"{name} diff payload 形状漂移:T12-2 前端须联动评审"


def _call_response(name: str, arguments: dict[str, Any]) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(id="c1", name=name, arguments=json.dumps(arguments, ensure_ascii=False))
            ],
        ),
        usage=Usage(input_tokens=5, output_tokens=2),
        finish_reason="tool_calls",
    )


def test_write_and_edit_diff_payload_snapshots(tmp_path: Path) -> None:
    """write / edit 各产出冻结的 diff payload(前后全文 + unified diff + 涉及文件)。"""
    policy = SafetyPolicy(tmp_path)
    written = write_payload(policy, path="src/发条.py", content="发条供力\n擒纵控速\n")
    _snapshot("write_file.json", written)
    assert written["created"] is True
    assert (tmp_path / "src" / "发条.py").read_text(encoding="utf-8") == "发条供力\n擒纵控速\n"

    edited = edit_payload(policy, path="src/发条.py", old_string="擒纵控速", new_string="精密受控")
    _snapshot("edit_file.json", edited)
    assert edited["replacements"] == 1
    assert edited["created"] is False
    assert "发条供力\n精密受控" in edited["after"]


def test_write_tools_schemas_are_strict() -> None:
    """写工具参数 schema 全 required + additionalProperties=False(strict 口径)。"""
    for instance in build_write_tools(SafetyPolicy(Path.cwd())):
        parameters = instance.spec.parameters
        assert parameters["additionalProperties"] is False
        assert set(parameters["required"]) == set(parameters["properties"])


def test_ambiguous_old_string_is_rejected(tmp_path: Path) -> None:
    """old_string 不唯一即拒绝,并给出「附更多上下文 / replace_all」的可自愈提示。"""
    policy = SafetyPolicy(tmp_path)
    write_payload(policy, path="a.txt", content="foo\nfoo\n")
    with pytest.raises(ValueError, match="不唯一"):
        edit_payload(policy, path="a.txt", old_string="foo", new_string="bar")
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "foo\nfoo\n"  # 拒绝即零副作用

    replaced = edit_payload(
        policy, path="a.txt", old_string="foo", new_string="bar", replace_all=True
    )
    assert replaced["replacements"] == 2
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "bar\nbar\n"


def test_readonly_and_outside_root_are_rejected(tmp_path: Path, monkeypatch: Any) -> None:
    """只读文件(OS 拒绝)/ 根外路径 / 未命中 old_string 三类错误路径。"""
    policy = SafetyPolicy(tmp_path)
    write_payload(policy, path="a.txt", content="hello\n")

    monkeypatch.setattr("mainspring_coding_tools.files.os.access", lambda *args: False)
    with pytest.raises(PermissionError, match="只读"):
        edit_payload(policy, path="a.txt", old_string="hello", new_string="world")
    with pytest.raises(PermissionError, match="只读"):
        write_payload(policy, path="a.txt", content="world\n")
    monkeypatch.undo()

    with pytest.raises(ValueError, match="越出项目根"):
        write_payload(policy, path="../outside.txt", content="x")
    with pytest.raises(ValueError, match="未在"):
        edit_payload(policy, path="a.txt", old_string="不存在", new_string="x")
    with pytest.raises(ValueError, match="不能为空"):
        edit_payload(policy, path="a.txt", old_string="", new_string="x")


async def test_approval_hook_can_be_disabled() -> None:
    """审批开关关闭后写工具直接放行(为 T10-6 的 yaml 配置驱动验证铺路)。"""
    from mainspring.types import HookVerdict, RunContext

    hook = ApprovalHook(["write_file"], enabled=False)
    ctx: RunContext[Any] = RunContext(run_id="r1", deps=None, usage=Usage())
    verdict = await hook.pre_tool_use(ToolCall(id="c1", name="write_file", arguments="{}"), ctx)
    assert verdict == HookVerdict(action="allow")


async def test_run_pending_then_approve_executes_write(tmp_path: Path) -> None:
    """真实链路:run → Hook require_approval → pending(文件未写)→ approve → finished。"""
    policy = SafetyPolicy(tmp_path)
    arguments = {"path": "notes/中文.txt", "content": "发条供力\n"}
    model = TestModel([_call_response("write_file", arguments), "已完成"])
    agent = Agent(
        name="coding",
        instructions="编码助手",
        model=model,
        tools=build_write_tools(policy),
        hooks=[ApprovalHook(["write_file", "edit_file"])],
    )
    sink = ListSink()
    runner = Runner(sink=sink)

    pending = await runner.run(agent, "写一段笔记")
    assert pending.status == "pending"
    assert [item.call.id for item in pending.pending] == ["c1"]
    assert "approval_pending" in sink.types()
    assert not (tmp_path / "notes" / "中文.txt").exists(), "挂起必须发生在工具执行之前"

    finished = await runner.approve(pending.run_id, "c1", agent)
    assert finished is not None
    assert finished.status == "finished"
    assert (tmp_path / "notes" / "中文.txt").read_text(encoding="utf-8") == "发条供力\n"
    assert "tool_call" in sink.types()
    tool_events = [event for event in sink.events if event.type == "tool_call"]
    payload = json.loads(
        tool_events[-1]
        .payload["result"]["content"]
        .removeprefix("<tool_result>")
        .removesuffix("</tool_result>")
        .strip()
    )
    assert payload["tool"] == "write_file"
    assert payload["unified_diff"].startswith("--- a/notes/中文.txt")
