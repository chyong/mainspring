"""T1-7 扩展:approve / deny / resume 裁决语义(快照驱动,不接 Hook 触发)。

与 test_hitl.py 的分工:那边走「Hook require_approval → 挂起」的真实触发链路;
这边用手工构造的 RunSnapshot 直接落在 checkpoint 上,专钉裁决侧不变量——恢复的
入口是快照而不是活对象,快照驱动才能覆盖「进程重启后审批」的语义。

核心不变量:
- 部分裁决(仍有 pending 剩余)返回 None,快照保持 pending;全部裁决完才恢复
  执行并返回 RunResult,事件流以 approval_resolved 领衔;
- deny 把理由以 is_error 工具消息回填给模型(与 Hook deny 同貌,模型可改道);
- TTL 过期一次性 deny 全部 pending 且快照收口 finished;saved_at 未记录(0)时
  不判过期——缺失时效数据不能成为自动拒绝审批的理由;
- resume 只接受无可裁决 pending 的快照;无快照 / 状态不对 / agent 名不符 /
  call 不在待审批集合,四种非法入口都明确报错。
"""

from __future__ import annotations

import json
import time
from datetime import timedelta

import pytest
from mainspring import Agent, Runner, tool
from mainspring.errors import AgentRunError
from mainspring.model import ModelSettings, TestModel
from mainspring.session import MemoryStore, Session
from mainspring.types import (
    Message,
    ModelResponse,
    PendingCall,
    RunConfig,
    RunEvent,
    RunResult,
    RunSnapshot,
    ToolCall,
    Usage,
)


class ListSink:
    """测试用 TracingSink:记录全部事件,零控制台输出。"""

    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, event_type: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == event_type]


@tool
def echo(text: str) -> str:
    """原样返回输入。"""
    return text


def _response(text: str) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text),
        usage=Usage(input_tokens=1, output_tokens=1),
        finish_reason="stop",
    )


def _agent(model: TestModel, *, name: str = "demo") -> Agent:
    return Agent(
        name=name,
        instructions="你是一个助手",
        model=model,
        model_settings=ModelSettings(temperature=0.2),
        tools=[echo],
    )


def _call(call_id: str = "c1") -> ToolCall:
    return ToolCall(id=call_id, name="echo", arguments=json.dumps({"text": "hi"}))


def _pending_messages(call_ids: list[str]) -> list[Message]:
    calls = [_call(call_id) for call_id in call_ids]
    return [
        Message(id="run_1-0", role="user", content="hi"),
        Message(id="run_1-1", role="assistant", content="", tool_calls=calls),
    ]


def _snapshot(
    call_ids: list[str],
    *,
    status: str = "pending",
    config: RunConfig | None = None,
    saved_at: float | None = None,
    messages: list[Message] | None = None,
    session_id: str | None = None,
) -> RunSnapshot:
    calls = [_call(call_id) for call_id in call_ids]
    return RunSnapshot(
        agent_name="demo",
        session_id=session_id,
        messages=messages if messages is not None else _pending_messages(call_ids),
        step_id=1,
        pending=[PendingCall(call=call, reason="需要审批") for call in calls],
        config=config or RunConfig(),
        status=status,  # type: ignore[arg-type]
        saved_at=time.time() if saved_at is None else saved_at,
    )


async def test_approve_last_pending_resumes_and_finishes() -> None:
    """最后一批 pending 批准后立即恢复执行:run_id 沿用,恢复即一次新 run 的开端。"""
    sink = ListSink()
    runner = Runner(sink=sink)
    await runner.checkpoint.save_step("run_1", _snapshot(["c1"]))
    agent = _agent(TestModel([_response("done")]))

    result = await runner.approve("run_1", "c1", agent)

    assert isinstance(result, RunResult)
    assert result.status == "finished"
    assert result.message is not None
    assert result.message.text_content() == "done"
    assert [event.type for event in sink.events] == [
        "approval_resolved",
        "tool_call",
        "run_started",  # 恢复即一次 run 的开端(run_id 不变,payload 带 resumed)
        "llm_call",
        "run_finished",
    ]
    assert sink.events[0].payload == {"call_id": "c1", "decision": "approve", "reason": None}
    assert agent.model.provider.name == "test"
    assert agent.model.calls[0].messages[-1].role == "tool"
    assert "hi" in agent.model.calls[0].messages[-1].text_content()


async def test_approve_partial_keeps_pending_and_returns_none() -> None:
    """部分裁决不触发执行:返回 None,剩余 pending 留在快照里等下一次裁决。"""
    runner = Runner(sink=ListSink())
    await runner.checkpoint.save_step("run_1", _snapshot(["c1", "c2"]))
    agent = _agent(TestModel([_response("done")]))

    first = await runner.approve("run_1", "c1", agent)
    assert first is None
    snapshot = await runner.checkpoint.load_run("run_1")
    assert snapshot is not None
    assert [pending.call.id for pending in snapshot.pending] == ["c2"]

    second = await runner.approve("run_1", "c2", agent)
    assert isinstance(second, RunResult)
    assert second.status == "finished"


async def test_deny_feeds_reason_back_to_model() -> None:
    sink = ListSink()
    runner = Runner(sink=sink)
    await runner.checkpoint.save_step("run_1", _snapshot(["c1"]))
    agent = _agent(TestModel([_response("改为其他方式")]))

    result = await runner.deny("run_1", "c1", agent, reason="没有权限")

    assert isinstance(result, RunResult)
    tool_message = agent.model.calls[0].messages[-1]
    assert tool_message.role == "tool"
    assert tool_message.tool_is_error is True
    assert "审批未通过:没有权限" in tool_message.text_content()
    resolved = sink.events[0]
    assert resolved.payload["decision"] == "deny"
    assert resolved.payload["reason"] == "没有权限"


async def test_deny_without_reason_and_partial_keeps_pending() -> None:
    runner = Runner(sink=ListSink())
    await runner.checkpoint.save_step("run_1", _snapshot(["c1", "c2"]))
    agent = _agent(TestModel([_response("ok")]))

    first = await runner.deny("run_1", "c1", agent)
    assert first is None
    snapshot = await runner.checkpoint.load_run("run_1")
    assert snapshot is not None
    assert [pending.call.id for pending in snapshot.pending] == ["c2"]
    denied = snapshot.messages[-1]
    assert denied.tool_is_error is True
    assert "审批未通过" in denied.text_content()

    second = await runner.deny("run_1", "c2", agent, reason="也不行")
    assert isinstance(second, RunResult)


async def test_ttl_expired_denies_all_and_raises() -> None:
    """TTL 过期是「全体拒绝」而非单条:pending 清空、快照收口,模型一次都不被调。"""
    sink = ListSink()
    runner = Runner(sink=sink)
    config = RunConfig(approval_ttl=timedelta(seconds=5))
    await runner.checkpoint.save_step(
        "run_1", _snapshot(["c1", "c2"], config=config, saved_at=time.time() - 100)
    )
    agent = _agent(TestModel([_response("unused")]))

    with pytest.raises(AgentRunError, match="审批窗口已关闭"):
        await runner.approve("run_1", "c1", agent)

    snapshot = await runner.checkpoint.load_run("run_1")
    assert snapshot is not None
    assert snapshot.status == "finished"
    assert snapshot.pending == []
    resolved = sink.of_type("approval_resolved")
    assert [event.payload["decision"] for event in resolved] == ["deny", "deny"]
    assert all(event.payload["reason"] == "ttl_expired" for event in resolved)
    assert agent.model.calls == []


async def test_ttl_without_saved_at_is_not_expired() -> None:
    """无挂起时刻(旧快照 / 手工构造)不判过期:宁可放行,不因数据缺失误杀审批。"""
    runner = Runner(sink=ListSink())
    config = RunConfig(approval_ttl=timedelta(seconds=1))
    await runner.checkpoint.save_step("run_1", _snapshot(["c1"], config=config, saved_at=0.0))
    agent = _agent(TestModel([_response("done")]))

    result = await runner.approve("run_1", "c1", agent)

    assert isinstance(result, RunResult)


async def test_ttl_not_yet_expired_allows_approval() -> None:
    runner = Runner(sink=ListSink())
    config = RunConfig(approval_ttl=timedelta(hours=1))
    await runner.checkpoint.save_step("run_1", _snapshot(["c1"], config=config))
    agent = _agent(TestModel([_response("done")]))

    result = await runner.approve("run_1", "c1", agent)

    assert isinstance(result, RunResult)


async def test_resume_from_snapshot_executes_unanswered_calls() -> None:
    """resume 契约:快照已无 pending 时,把未回答的 tool_call 补执行后继续 run。"""
    runner = Runner(sink=ListSink())
    snapshot = _snapshot(["c1"], status="pending")
    snapshot.pending = []
    await runner.checkpoint.save_step("run_1", snapshot)
    agent = _agent(TestModel([_response("done")]))

    result = await runner.resume("run_1", agent)

    assert result.status == "finished"
    assert agent.model.calls[0].messages[-1].role == "tool"


async def test_resume_without_assistant_continues_from_messages() -> None:
    """历史缺 assistant 轮(挂起前模型尚未产出)也能续:从现有消息直接继续调模型。"""
    runner = Runner(sink=ListSink())
    snapshot = _snapshot(
        [],
        status="pending",
        messages=[Message(id="run_1-0", role="user", content="hi")],
    )
    await runner.checkpoint.save_step("run_1", snapshot)
    agent = _agent(TestModel([_response("done")]))

    result = await runner.resume("run_1", agent)

    assert result.status == "finished"
    assert result.message is not None


async def test_resume_rebuilds_session_and_appends_history() -> None:
    store = MemoryStore()
    runner = Runner(sink=ListSink(), store=store)
    session = Session("s1", store)
    session.begin_run()  # 挂起期间会话保持活跃(T2-7 语义)
    snapshot = _snapshot(["c1"], session_id="s1")
    snapshot.pending = []
    await runner.checkpoint.save_step("run_1", snapshot)
    agent = _agent(TestModel([_response("done")]))

    result = await runner.resume("run_1", agent)

    assert result.status == "finished"
    assert not session.is_active
    messages = await store.load("s1")
    assert [message.role for message in messages] == ["user", "assistant", "tool", "assistant"]


async def test_resume_session_not_active_begins_run() -> None:
    """会话不活跃(如进程重启后)时 resume 自行 begin_run:恢复路径不依赖外部先开会话。"""
    store = MemoryStore()
    runner = Runner(sink=ListSink(), store=store)
    snapshot = _snapshot(["c1"], session_id="s1")
    snapshot.pending = []
    await runner.checkpoint.save_step("run_1", snapshot)
    agent = _agent(TestModel([_response("done")]))

    result = await runner.resume("run_1", agent)

    assert result.status == "finished"
    assert not Session("s1", store).is_active
    assert len(await store.load("s1")) == 4


async def test_resume_rejects_unresolved_pending() -> None:
    """resume 不是绕过审批的后门:pending 未清空时明确拒绝。"""
    runner = Runner(sink=ListSink())
    await runner.checkpoint.save_step("run_1", _snapshot(["c1"]))
    agent = _agent(TestModel([_response("unused")]))

    with pytest.raises(AgentRunError, match="待审批"):
        await runner.resume("run_1", agent)


async def test_decision_errors_for_missing_snapshot_and_bad_state() -> None:
    """四种非法裁决入口各自报错:无快照 / 状态不符 / agent 名与快照不一致 / call 不在集合。"""
    runner = Runner(sink=ListSink())
    agent = _agent(TestModel([_response("unused")]))

    with pytest.raises(AgentRunError, match="无快照"):
        await runner.resume("run_missing", agent)

    await runner.checkpoint.save_step("run_1", _snapshot(["c1"], status="finished"))
    with pytest.raises(AgentRunError, match="不在可处理态"):
        await runner.approve("run_1", "c1", agent)

    await runner.checkpoint.save_step("run_1", _snapshot(["c1"]))
    with pytest.raises(AgentRunError, match="不一致"):
        await runner.approve("run_1", "c1", _agent(TestModel([_response("unused")]), name="other"))

    with pytest.raises(AgentRunError, match=r"不在.*待审批集合"):
        await runner.approve("run_1", "c9", agent)
