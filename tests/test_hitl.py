"""T2-7:HITL 审批挂起 / 恢复(端到端,由 Hook 的 require_approval 触发)。

与 `test_approval.py` 的分工:那边用手工构造的快照验证 approve / deny / resume 的裁决
语义,这边走**真实链路**——Agent.hooks 声明策略 → pre_tool_use 返回 require_approval →
Runner 在工具执行前挂起落快照 → 审批人裁决后从快照恢复。覆盖:挂起视图与「工具未执行」
不变量、approve 执行并收口、deny 后模型改道、串行多调用逐个裁决、reason 兜底文案、
reason 跨进程(SQLite)可读、TTL 跨进程过期、deps 重注入、Session 悬空调用自愈。
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

import pytest
from mainspring.agent import Agent
from mainspring.errors import AgentRunError
from mainspring.hooks import Hook
from mainspring.model import ModelSettings, TestModel
from mainspring.runner import RunConfig, Runner
from mainspring.tool import tool
from mainspring.types import (
    HookVerdict,
    Message,
    ModelResponse,
    RunContext,
    RunEvent,
    RunResult,
    ToolCall,
    ToolResult,
    Usage,
)

# 可选外挂缺失即整文件跳过:依赖用 importorskip 表达,CI 不再手写 --ignore 名单
pytest.importorskip("mainspring_session_sqlite", reason="缺 mainspring-session-sqlite 外挂")
from mainspring_session_sqlite import open_sqlite

_EXECUTED: list[str] = []  # 工具真实执行记录:挂起必须发生在执行之前


class ListSink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def types(self) -> list[str]:
        return [event.type for event in self.events]

    def of_type(self, event_type: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == event_type]


class RequireApproval:
    """把指定工具升级为人工审批(Hook 侧唯一职责:给出裁决与理由)。"""

    name = "needs-approval"

    def __init__(self, tools: Sequence[str], reason: str | None = "写操作需人工确认") -> None:
        self.tools = set(tools)
        self.reason = reason
        self.posts: list[tuple[str, str, Any]] = []

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
        if call.name in self.tools:
            return HookVerdict(action="require_approval", reason=self.reason)
        return HookVerdict(action="allow")

    async def post_tool_use(self, call: ToolCall, result: ToolResult, ctx: RunContext[Any]) -> None:
        self.posts.append((call.name, result.content, ctx.deps))


@tool
def echo(text: str) -> str:
    """原样返回输入。"""
    _EXECUTED.append(f"echo:{text}")
    return text


@tool
def add(a: int, b: int) -> int:
    """两数相加。"""
    _EXECUTED.append(f"add:{a}+{b}")
    return a + b


def _calls(*specs: tuple[str, str]) -> ModelResponse:
    """specs = [(call_id, 工具名), ...];参数按工具名生成。"""
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(
                    id=call_id,
                    name=name,
                    arguments='{"a":1,"b":2}' if name == "add" else '{"text":"hi"}',
                )
                for call_id, name in specs
            ],
        ),
        usage=Usage(input_tokens=5, output_tokens=2),
        finish_reason="tool_calls",
    )


def _text(text: str) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text),
        usage=Usage(input_tokens=3, output_tokens=1),
        finish_reason="stop",
    )


def _agent(
    model: TestModel,
    *,
    hooks: Sequence[Hook] = (),
    allowed_tools: Sequence[str] | None = None,
) -> Agent:
    return Agent(
        name="demo",
        instructions="你是一个助手",
        model=model,
        # 串行裁决语义:多个工具调用逐个裁决(并行模式整批挂起,见 T3-6)
        model_settings=ModelSettings(temperature=0.0, parallel_tool_calls=False),
        tools=[echo, add],
        hooks=list(hooks),
        allowed_tools=None if allowed_tools is None else list(allowed_tools),
    )


def _answered(history: Sequence[Message]) -> list[str]:
    return [
        message.tool_call_id
        for message in history
        if message.role == "tool" and message.tool_call_id is not None
    ]


def _assert_no_history_holes(history: Sequence[Message]) -> None:
    answered = _answered(history)
    for message in history:
        for call in message.tool_calls:
            assert call.id in answered, f"调用 {call.id} 没有 tool 结果(历史空洞)"
    assert len(answered) == len(set(answered)), "同一调用出现多条 tool 结果"


@pytest.fixture(autouse=True)
def _clean_executed() -> None:
    _EXECUTED.clear()


async def test_require_approval_suspends_before_tool_runs() -> None:
    sink = ListSink()
    hook = RequireApproval({"echo"})
    runner = Runner(sink=sink)
    session = runner.session("hitl-suspend")  # 挂起后不释放,各用例用各自 session_id
    agent = _agent(TestModel([_calls(("c1", "echo")), _text("不该走到这里")]), hooks=[hook])

    result = await runner.run(agent, "帮我 echo 一下", session=session)

    # ① 挂起视图:「pending 句柄」即 RunResult,不新增公开类型
    assert result.status == "pending"
    assert result.message is None
    assert [pending.call.id for pending in result.pending] == ["c1"]
    assert result.pending[0].reason == "写操作需人工确认"
    # ② 挂起点在工具执行前:副作用的绝对边界
    assert _EXECUTED == []
    # ③ 事件:hook 审计 + approval_pending,且没有 run_finished(挂起不是终态)
    assert sink.types() == ["run_started", "llm_call", "hook", "approval_pending"]
    assert sink.of_type("hook")[0].payload == {
        "hook_name": "needs-approval",
        "verdict": "require_approval",
        "reason": "写操作需人工确认",
        "call_id": "c1",
    }
    assert sink.of_type("approval_pending")[0].payload == {
        "call_id": "c1",
        "reason": "写操作需人工确认",
    }
    # ④ 快照成为唯一权威,且 reason 随 pending 落库
    snapshot = await runner.checkpoint.load_run(result.run_id)
    assert snapshot is not None and snapshot.status == "pending"
    assert snapshot.pending[0].call.name == "echo"
    assert snapshot.pending[0].reason == "写操作需人工确认"
    assert snapshot.session_id == "hitl-suspend"
    # ⑤ 挂起期间会话保持活跃(§2.9):审批未收口不得释放
    assert session.is_active
    session.end_run()  # 收尾:真实系统由此后的 approve / deny / TTL 释放,这里避免污染其他用例


async def test_approve_executes_suspended_call_and_heals_session() -> None:
    sink = ListSink()
    hook = RequireApproval({"echo"})
    runner = Runner(sink=sink)
    session = runner.session("hitl-approve")
    model = TestModel([_calls(("c1", "echo")), _text("已 echo")])
    agent = _agent(model, hooks=[hook])

    suspended = await runner.run(agent, "帮我 echo 一下", session=session)
    # 挂起时 Session 已 append:assistant 的 tool_call 尚未回填(悬空),恢复后由 id 幂等补齐
    history = await session.load()
    assert _answered(history) == []

    sink.events.clear()
    result = await runner.approve(suspended.run_id, "c1", agent, reason="看过了")

    assert isinstance(result, RunResult)
    assert result.status == "finished"
    assert result.message is not None and result.message.text_content() == "已 echo"
    # ① 批准即执行,且 post Hook 得到观察机会
    assert _EXECUTED == ["echo:hi"]
    assert [name for name, _content, _deps in hook.posts] == ["echo"]
    # ② 事件顺序:裁决 → 执行 → 恢复 → 模型 → 终态
    assert sink.types() == [
        "approval_resolved",
        "tool_call",
        "run_started",
        "llm_call",
        "run_finished",
    ]
    assert sink.of_type("approval_resolved")[0].payload == {
        "call_id": "c1",
        "decision": "approve",
        "reason": "看过了",
    }
    # ③ 悬空调用被补齐,历史无空洞也不重复
    healed = await session.load()
    assert _answered(healed) == ["c1"]
    _assert_no_history_holes(healed)
    assert not session.is_active


async def test_deny_feeds_reason_and_model_reroutes() -> None:
    sink = ListSink()
    hook = RequireApproval({"echo"})
    runner = Runner(sink=sink)
    model = TestModel([_calls(("c1", "echo")), _calls(("c2", "add")), _text("改用加法了")])
    agent = _agent(model, hooks=[hook])

    suspended = await runner.run(agent, "帮我 echo 一下")
    result = await runner.deny(suspended.run_id, "c1", agent, reason="涉及外部写操作")

    assert isinstance(result, RunResult) and result.status == "finished"
    # ① 拒绝理由进模型可见内容,且与 Hook deny 同貌(is_error=True)
    denied = model.calls[1].messages[-1]
    assert denied.role == "tool" and denied.tool_is_error is True
    assert "审批未通过:涉及外部写操作" in denied.text_content()
    # ② 模型改道:换成不需要审批的 add 并正常收口
    assert _EXECUTED == ["add:1+2"]
    assert result.message is not None and result.message.text_content() == "改用加法了"
    assert [name for name, _content, _deps in hook.posts] == ["add"]  # deny 没执行 echo


async def test_serial_calls_are_decided_one_by_one() -> None:
    """同一消息两个调用都要审批:首个即挂起,恢复后第二个才被考察(§2.2)。"""
    sink = ListSink()
    runner = Runner(sink=sink)
    model = TestModel([_calls(("c1", "echo"), ("c2", "echo")), _text("两个都做完了")])
    agent = _agent(model, hooks=[RequireApproval({"echo"})])

    first = await runner.run(agent, "两次 echo")
    assert first.status == "pending"
    assert [pending.call.id for pending in first.pending] == ["c1"]
    assert _EXECUTED == []  # 串行:第二个调用连考察都还没到

    after_first = await runner.approve(first.run_id, "c1", agent)
    # 部分裁决后仍需挂起:第二次挂起由恢复后的 Hook 考察触发
    assert isinstance(after_first, RunResult)
    assert after_first.status == "pending"
    assert [pending.call.id for pending in after_first.pending] == ["c2"]
    assert _EXECUTED == ["echo:hi"]

    done = await runner.approve(first.run_id, "c2", agent)
    assert isinstance(done, RunResult) and done.status == "finished"
    assert _EXECUTED == ["echo:hi", "echo:hi"]
    assert len(sink.of_type("approval_pending")) == 2
    assert [event.payload["call_id"] for event in sink.of_type("approval_resolved")] == [
        "c1",
        "c2",
    ]
    _assert_no_history_holes(model.calls[-1].messages)


async def test_reason_falls_back_when_hook_omits_it() -> None:
    """Hook 不给 reason 时兜底文案带工具名:审批人不能面对一句没有上下文的「待审批」。"""
    runner = Runner(sink=ListSink())
    agent = _agent(
        TestModel([_calls(("c1", "echo"))]), hooks=[RequireApproval({"echo"}, reason=None)]
    )

    result = await runner.run(agent, "帮我 echo 一下")

    assert result.pending[0].reason == "工具 echo 需人工审批"


async def test_pending_reason_is_readable_after_process_restart(tmp_path: Any) -> None:
    """跨进程:挂起落 SQLite,「重启」后新 Runner 仍读得到理由并接着批。"""
    path = tmp_path / "session.db"
    store, checkpoint = open_sqlite(path)
    runner = Runner(store=store, checkpoint=checkpoint, sink=ListSink())
    session = runner.session("hitl-restart")
    agent = _agent(
        TestModel([_calls(("c1", "echo")), _text("跨进程完成")]),
        hooks=[RequireApproval({"echo"})],
    )

    suspended = await runner.run(agent, "帮我 echo 一下", session=session)
    assert suspended.status == "pending"

    # 「重启」:全新实例指向同一文件;审批人只从库里读到理由
    store2, checkpoint2 = open_sqlite(path)
    snapshot = await checkpoint2.load_run(suspended.run_id)
    assert snapshot is not None and snapshot.status == "pending"
    assert snapshot.pending[0].reason == "写操作需人工确认"
    assert snapshot.session_id == "hitl-restart"

    sink2 = ListSink()
    result = await Runner(store=store2, checkpoint=checkpoint2, sink=sink2).approve(
        suspended.run_id, "c1", agent
    )

    assert result is not None and result.status == "finished"
    assert result.message is not None and result.message.text_content() == "跨进程完成"
    assert _EXECUTED == ["echo:hi"]
    history = await store2.load("hitl-restart")
    assert _answered(history) == ["c1"]
    _assert_no_history_holes(history)


async def test_ttl_expiry_across_process_denies_everything(tmp_path: Any) -> None:
    """审批窗隔夜才点开:TTL 判定通道是落库的 saved_at,重启后仍生效。"""
    path = tmp_path / "session.db"
    store, checkpoint = open_sqlite(path)
    runner = Runner(store=store, checkpoint=checkpoint, sink=ListSink())
    cfg = RunConfig(approval_ttl=timedelta(minutes=10))
    agent = _agent(TestModel([_calls(("c1", "echo"))]), hooks=[RequireApproval({"echo"})])

    suspended = await runner.run(agent, "帮我 echo 一下", cfg=cfg)
    # 把挂起时刻改早,等价于「审批人 10 分钟后再来看」
    snapshot = await checkpoint.load_run(suspended.run_id)
    assert snapshot is not None
    snapshot.saved_at = time.time() - 3600
    await checkpoint.save_step(suspended.run_id, snapshot)

    store2, checkpoint2 = open_sqlite(path)
    sink2 = ListSink()
    with pytest.raises(AgentRunError, match="审批窗口已关闭"):
        await Runner(store=store2, checkpoint=checkpoint2, sink=sink2).approve(
            suspended.run_id, "c1", agent
        )

    assert _EXECUTED == []  # 过期即拒绝,不执行
    resolved = sink2.of_type("approval_resolved")
    assert [(event.payload["decision"], event.payload["reason"]) for event in resolved] == [
        ("deny", "ttl_expired")
    ]
    closed = await checkpoint2.load_run(suspended.run_id)
    assert closed is not None and closed.status == "finished" and closed.pending == []


async def test_approve_streaming_emits_llm_deltas_on_resume() -> None:
    """恢复路径 streaming=True:恢复后的模型轮发 llm_delta(流式前端逐帧可见,T12-3)。

    默认 streaming=False 保持旧行为(恢复轮无 llm_delta,CLI / 既有用例不受影响);
    server 侧 approve/deny 传 True 与 spawn 的流式口径对齐。
    """
    sink = ListSink()
    hook = RequireApproval({"echo"})
    runner = Runner(sink=sink)
    model = TestModel([_calls(("c1", "echo")), _text("已 echo")])
    agent = _agent(model, hooks=[hook])

    suspended = await runner.run(agent, "帮我 echo 一下")
    sink.events.clear()
    result = await runner.approve(suspended.run_id, "c1", agent, streaming=True)

    assert isinstance(result, RunResult) and result.status == "finished"
    text_deltas = [
        event.payload["delta"].get("text", "")
        for event in sink.of_type("llm_delta")
        if event.payload.get("delta", {}).get("type") == "text"
    ]
    assert "".join(text_deltas) == "已 echo"


async def test_deps_are_reinjected_through_approve() -> None:
    """审批侧不经原 run 的执行栈:依赖必须显式重注入,否则 post Hook 拿到 None。"""
    sink = ListSink()
    hook = RequireApproval({"echo"})
    runner = Runner(sink=sink)
    agent = _agent(TestModel([_calls(("c1", "echo")), _text("ok")]), hooks=[hook])

    suspended = await runner.run(agent, "帮我 echo 一下")
    await runner.approve(suspended.run_id, "c1", agent, deps={"tenant": "t2"})

    assert hook.posts[0][2] == {"tenant": "t2"}


async def test_permission_hook_still_precedes_approval_hook() -> None:
    """白名单先于业务策略:越权调用直接 deny,不会走到「要求审批」。"""
    sink = ListSink()
    hook = RequireApproval({"echo"})
    runner = Runner(sink=sink)
    model = TestModel([_calls(("c1", "echo")), _text("换个工具")])
    agent = _agent(model, hooks=[hook], allowed_tools=["add"])

    result = await runner.run(agent, "帮我 echo 一下")

    assert result.status == "finished"  # 不挂起,直接按 deny 回填
    assert _EXECUTED == []
    verdicts = [event.payload["hook_name"] for event in sink.of_type("hook")]
    assert verdicts == ["permission"]  # deny 短路:审批 Hook 根本没被考察
    assert model.calls[1].messages[-1].tool_is_error is True
