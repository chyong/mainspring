"""T2-1:Hook 管道与三态裁决(§2.2)。

覆盖:声明序执行与 deny 短路、Hook 异常按 deny、deny > require_approval 优先级、
require_approval 的 reason 取首个、空管道零行为、post 仅观察(返回值丢弃 + 异常吞掉)、
Runner 侧 deny 回填与模型改道、挂起 pending 视图、approve 后执行且不重跑 Hook、
串行模式首个 require_approval 挂起 + 其后调用恢复后考察、挂起期 Session 保持 active。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from mainspring.agent import Agent
from mainspring.hooks import HookAudit, HookDecision, HookPipeline
from mainspring.model import ModelSettings, TestModel
from mainspring.runner import Runner
from mainspring.session import MemoryCheckpoint, MemoryStore
from mainspring.tool import Tool, tool
from mainspring.types import (
    HookVerdict,
    Message,
    ModelResponse,
    RunContext,
    RunEvent,
    ToolCall,
    ToolResult,
    Usage,
)
from pydantic import ValidationError


class ListSink:
    """测试用 TracingSink:记录事件,零控制台输出。"""

    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, event_type: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == event_type]


class RecordingHook:
    """可配置 Hook:记录 pre / post 调用,按需返回裁决或抛异常。"""

    def __init__(
        self,
        name: str = "recorder",
        verdict: HookVerdict | None = None,
        *,
        error: Exception | None = None,
        verdicts: dict[str, HookVerdict] | None = None,
    ) -> None:
        self.name = name
        self.verdict = verdict or HookVerdict(action="allow")
        self.error = error
        self.verdicts = verdicts or {}
        self.pre_calls: list[ToolCall] = []
        self.post_calls: list[tuple[ToolCall, ToolResult]] = []

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
        self.pre_calls.append(call)
        if self.error is not None:
            raise self.error
        return self.verdicts.get(call.id, self.verdict)

    async def post_tool_use(self, call: ToolCall, result: ToolResult, ctx: RunContext[Any]) -> None:
        self.post_calls.append((call, result))


def _ctx() -> RunContext[Any]:
    return RunContext(run_id="run-1", deps=None, usage=Usage(), step_id=1)


def _call(call_id: str = "c1", name: str = "add") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=json.dumps({"a": 1, "b": 2}))


# ---------------------------------------------------------------- 管道单元


async def test_pipeline_runs_in_declaration_order_and_deny_short_circuits() -> None:
    """声明序执行,deny 即短路:后续 Hook 不被考察,审计只记到短路前。"""
    first = RecordingHook("first")
    second = RecordingHook("second", HookVerdict(action="deny", reason="越权"))
    third = RecordingHook("third")

    decision = await HookPipeline([first, second, third]).pre(_call(), _ctx())

    assert decision.denied
    assert decision.reason == "越权"
    assert [audit.hook_name for audit in decision.audits] == ["first", "second"]
    assert third.pre_calls == []  # deny 短路:第三个 Hook 未被考察


async def test_pipeline_hook_exception_is_denied_and_audited() -> None:
    """Hook 异常按 deny 收口并进审计(fail-closed):策略设施故障不得放大成放行。"""
    hook = RecordingHook("破 hook", error=RuntimeError("策略库连接失败"))

    decision = await HookPipeline([hook]).pre(_call(), _ctx())

    assert decision.denied
    assert decision.reason is not None
    assert "破 hook" in decision.reason and "RuntimeError" in decision.reason
    assert decision.audits[0].verdict.action == "deny"


async def test_pipeline_deny_outranks_require_approval() -> None:
    approve_hook = RecordingHook("审批", HookVerdict(action="require_approval", reason="要审"))
    deny_hook = RecordingHook("禁", HookVerdict(action="deny", reason="禁止"))

    decision = await HookPipeline([approve_hook, deny_hook]).pre(_call(), _ctx())

    # require_approval 不短路:后续 deny 仍须考察,否则优先级 deny > require_approval 不成立
    assert decision.denied
    assert decision.reason == "禁止"


async def test_pipeline_first_require_approval_wins_reason() -> None:
    first = RecordingHook("a", HookVerdict(action="require_approval", reason="首个理由"))
    second = RecordingHook("b", HookVerdict(action="require_approval", reason="第二个理由"))

    decision = await HookPipeline([first, second]).pre(_call(), _ctx())

    assert decision.requires_approval
    assert decision.reason == "首个理由"  # 声明序首个,不拼接
    assert len(decision.audits) == 2  # 两个 Hook 都考察过,审计完整


async def test_pipeline_empty_and_post_observer_is_passive() -> None:
    """空管道零行为;post 是观察者:返回值丢弃、异常吞掉,不得影响执行方。"""

    class BrokenPostHook(RecordingHook):
        async def post_tool_use(
            self, call: ToolCall, result: ToolResult, ctx: RunContext[Any]
        ) -> Any:
            self.post_calls.append((call, result))
            raise RuntimeError("观察者崩了")  # post 异常必须吞掉

    empty = HookPipeline()
    assert len(empty) == 0 and empty.hooks == ()
    assert (await empty.pre(_call(), _ctx())).allowed

    hook = BrokenPostHook()
    pipeline = HookPipeline([hook])
    assert len(pipeline) == 1
    await pipeline.post(_call(), ToolResult(call_id="c1", content="ok"), _ctx())
    assert len(hook.post_calls) == 1  # 观察到执行结果,但异常不影响调用方


def test_hook_audit_payload_matches_event_contract() -> None:
    """审计 payload 就是事件契约:trace 里 hook 事件的字段以此为准,消费方按此解析。"""
    audit = HookAudit(
        hook_name="whitelist", verdict=HookVerdict(action="deny", reason="不在白名单"), call_id="c1"
    )
    assert audit.payload() == {
        "hook_name": "whitelist",
        "verdict": "deny",
        "reason": "不在白名单",
        "call_id": "c1",
    }


def test_hook_decision_properties_map_three_states() -> None:
    """三态谓词互斥且自洽:allow / deny / require_approval 各映射到唯一谓词组合。"""
    allow = HookDecision(verdict=HookVerdict(action="allow"))
    deny = HookDecision(verdict=HookVerdict(action="deny", reason="x"))
    pending = HookDecision(verdict=HookVerdict(action="require_approval", reason="y"))
    assert (allow.allowed, allow.denied, allow.requires_approval) == (True, False, False)
    assert (deny.allowed, deny.denied, deny.reason) == (False, True, "x")
    assert (pending.allowed, pending.requires_approval, pending.reason) == (False, True, "y")


# ---------------------------------------------------------------- Runner 集成


@tool
def add(a: int, b: int) -> int:
    """两数相加。"""
    return a + b


def _response(text: str, *, tool_calls: list[ToolCall] | None = None) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text, tool_calls=tool_calls or []),
        usage=Usage(),
        finish_reason="tool_calls" if tool_calls else "stop",
    )


def _agent(model: TestModel, hooks: list[Any], tools: list[Tool]) -> Agent:
    # 本文件验收的是**串行**裁决语义(首个 require_approval 即挂起,其余恢复后再考察);
    # 并行模式(T3-6)是整批裁决后一次性挂起,语义不同,故显式关掉并行
    return Agent(
        name="demo",
        instructions="",
        model=model,
        model_settings=ModelSettings(parallel_tool_calls=False),
        tools=tools,
        hooks=hooks,
    )


async def test_hook_deny_backfills_error_and_model_can_redirect() -> None:
    sink = ListSink()
    executed: list[str] = []

    @tool
    def write_file(path: str) -> str:
        """写文件(危险动作)。"""
        executed.append(path)
        return path

    hook = RecordingHook("whitelist", HookVerdict(action="deny", reason="只读 agent 不允许写"))
    model = TestModel(
        [
            _response(
                "", tool_calls=[ToolCall(id="c1", name="write_file", arguments='{"path":"a"}')]
            ),
            _response("好的,我改为只回答问题"),
        ]
    )
    agent = _agent(model, [hook], [write_file])

    result = await Runner(sink=sink).run(agent, "帮我写文件")

    assert executed == []  # 工具未被执行
    assert result.status == "finished"
    assert result.message is not None and "只回答问题" in result.message.text_content()
    tool_events = sink.of_type("tool_call")
    assert tool_events[0].payload["result"]["is_error"] is True
    assert "只读 agent 不允许写" in tool_events[0].payload["result"]["content"]
    hook_events = sink.of_type("hook")
    assert hook_events[0].payload == {
        "hook_name": "whitelist",
        "verdict": "deny",
        "reason": "只读 agent 不允许写",
        "call_id": "c1",
    }


async def test_post_hook_observes_execution_only() -> None:
    hook = RecordingHook("auditor")
    model = TestModel(
        [
            _response("", tool_calls=[ToolCall(id="c1", name="add", arguments='{"a":1,"b":2}')]),
            _response("1+2=3"),
        ]
    )

    await Runner(sink=ListSink()).run(_agent(model, [hook], [add]), "算 1+2")

    assert len(hook.pre_calls) == 1
    assert len(hook.post_calls) == 1  # 执行后观察被调用
    assert hook.post_calls[0][1].is_error is False


async def test_post_hook_not_called_for_denied_call() -> None:
    hook = RecordingHook("deny-all", HookVerdict(action="deny", reason="禁"))
    model = TestModel(
        [
            _response("", tool_calls=[ToolCall(id="c1", name="add", arguments='{"a":1,"b":2}')]),
            _response("好"),
        ]
    )

    await Runner(sink=ListSink()).run(_agent(model, [hook], [add]), "算")

    assert len(hook.pre_calls) == 1
    assert hook.post_calls == []  # deny 无执行,post 不应观察


async def test_new_hook_changes_policy_without_touching_loop() -> None:
    """红线验证:同一 Agent 只改 hooks 声明,行为随策略变化。"""
    call = ToolCall(id="c1", name="add", arguments='{"a":2,"b":3}')

    async def run_with(hooks: list[Any]) -> str:
        model = TestModel([_response("", tool_calls=[call]), _response("done")])
        result = await Runner(sink=ListSink()).run(_agent(model, hooks, [add]), "算")
        return result.finish_reason or ""

    assert await run_with([]) == "stop"
    assert await run_with([RecordingHook("noop")]) == "stop"
    assert await run_with([RecordingHook("deny", HookVerdict(action="deny"))]) == "stop"


async def test_require_approval_suspends_with_pending_view() -> None:
    sink = ListSink()
    executed: list[int] = []

    @tool
    def transfer(amount: int) -> str:
        """转账(不可逆)。"""
        executed.append(amount)
        return "ok"

    hook = RecordingHook(
        "gate", HookVerdict(action="require_approval", reason="金额较大需人工确认")
    )
    model = TestModel(
        [_response("", tool_calls=[ToolCall(id="c1", name="transfer", arguments='{"amount":100}')])]
    )
    runner = Runner(sink=sink, checkpoint=MemoryCheckpoint())
    agent = _agent(model, [hook], [transfer])

    result = await runner.run(agent, "转账 100")

    assert result.status == "pending"
    assert result.message is None
    assert [item.call.id for item in result.pending] == ["c1"]
    assert result.pending[0].reason == "金额较大需人工确认"
    assert executed == []  # 未执行
    assert sink.of_type("approval_pending")[0].payload["call_id"] == "c1"
    assert sink.of_type("run_finished") == []  # 挂起不是终态


async def test_approve_executes_call_and_resumes_without_rerunning_hook() -> None:
    sink = ListSink()
    executed: list[int] = []

    @tool
    def transfer(amount: int) -> str:
        """转账(不可逆)。"""
        executed.append(amount)
        return "转账成功"

    hook = RecordingHook("gate", HookVerdict(action="require_approval", reason="需确认"))
    model = TestModel(
        [
            _response(
                "", tool_calls=[ToolCall(id="c1", name="transfer", arguments='{"amount":100}')]
            ),
            _response("转账已完成"),
        ]
    )
    runner = Runner(sink=sink, checkpoint=MemoryCheckpoint())
    agent = _agent(model, [hook], [transfer])

    pending = await runner.run(agent, "转账 100")
    assert pending.status == "pending"

    result = await runner.approve(pending.run_id, "c1", agent)

    assert result is not None and result.status == "finished"
    assert executed == [100]  # 批准后执行一次
    assert len(hook.pre_calls) == 1  # verdict 是时点决策:不重跑 Hook
    assert len(hook.post_calls) == 1  # 批准执行同样交 post 观察
    resolved = sink.of_type("approval_resolved")
    assert resolved[-1].payload == {"call_id": "c1", "decision": "approve", "reason": None}
    assert [event.payload["call_id"] for event in sink.of_type("tool_call")] == ["c1"]


async def test_approval_deny_feeds_reason_back_and_finishes() -> None:
    sink = ListSink()
    executed: list[int] = []

    @tool
    def transfer(amount: int) -> str:
        """转账(不可逆)。"""
        executed.append(amount)
        return "ok"

    hook = RecordingHook("gate", HookVerdict(action="require_approval", reason="需确认"))
    model = TestModel(
        [
            _response(
                "", tool_calls=[ToolCall(id="c1", name="transfer", arguments='{"amount":5}')]
            ),
            _response("已取消转账"),
        ]
    )
    runner = Runner(sink=sink, checkpoint=MemoryCheckpoint())
    agent = _agent(model, [hook], [transfer])

    pending = await runner.run(agent, "转账 5")
    result = await runner.deny(pending.run_id, "c1", agent, reason="金额有误")

    assert result is not None and result.status == "finished"
    assert executed == []
    assert result.message is not None and "已取消转账" in result.message.text_content()
    tool_event = sink.of_type("tool_call")[0]
    assert tool_event.payload["result"]["is_error"] is True
    assert "金额有误" in tool_event.payload["result"]["content"]


async def test_serial_mode_suspends_at_first_require_then_examines_rest() -> None:
    sink = ListSink()
    executed: list[int] = []

    @tool
    def transfer(amount: int) -> str:
        """转账(不可逆)。"""
        executed.append(amount)
        return "ok"

    @tool
    def read_balance() -> int:
        """查余额(无副作用)。"""
        executed.append(-1)
        return 0

    gate = RecordingHook(
        "gate",
        verdicts={
            "c1": HookVerdict(action="require_approval", reason="大额需确认"),
            "c2": HookVerdict(action="allow"),
        },
    )
    model = TestModel(
        [
            _response(
                "",
                tool_calls=[
                    ToolCall(id="c1", name="transfer", arguments='{"amount":900}'),
                    ToolCall(id="c2", name="read_balance", arguments="{}"),
                ],
            ),
            _response("处理完毕"),
        ]
    )
    runner = Runner(sink=sink, checkpoint=MemoryCheckpoint())
    agent = _agent(model, [gate], [transfer, read_balance])

    pending = await runner.run(agent, "大额转账并查余额")

    assert pending.status == "pending"
    assert [item.call.id for item in pending.pending] == ["c1"]  # 只挂起当前调用
    assert executed == []  # 串行:首个 require_approval 即挂起,后续未考察
    assert [call.id for call in gate.pre_calls] == ["c1"]

    result = await runner.approve(pending.run_id, "c1", agent)

    assert result is not None and result.status == "finished"
    assert executed == [900, -1]  # 恢复后 c2 才被考察并执行
    assert [call.id for call in gate.pre_calls] == ["c1", "c2"]


async def test_resume_can_suspend_again_for_next_guarded_call() -> None:
    """恢复路径再遇 require_approval:同一套挂起机制复用,不留半执行状态。"""
    sink = ListSink()
    executed: list[int] = []

    @tool
    def transfer(amount: int) -> str:
        """转账(不可逆)。"""
        executed.append(amount)
        return "ok"

    gate = RecordingHook("gate", HookVerdict(action="require_approval", reason="逐笔确认"))
    model = TestModel(
        [
            _response(
                "",
                tool_calls=[
                    ToolCall(id="c1", name="transfer", arguments='{"amount":1}'),
                    ToolCall(id="c2", name="transfer", arguments='{"amount":2}'),
                ],
            ),
            _response("两笔都完成"),
        ]
    )
    runner = Runner(sink=sink, checkpoint=MemoryCheckpoint())
    agent = _agent(model, [gate], [transfer])

    first = await runner.run(agent, "转两笔")
    assert first.status == "pending" and [item.call.id for item in first.pending] == ["c1"]

    second = await runner.approve(first.run_id, "c1", agent)
    assert second is not None and second.status == "pending"
    assert [item.call.id for item in second.pending] == ["c2"]  # 恢复后再挂起到下一笔
    assert executed == [1]

    third = await runner.approve(first.run_id, "c2", agent)
    assert third is not None and third.status == "finished"
    assert executed == [1, 2]
    assert [call.id for call in gate.pre_calls] == ["c1", "c2"]  # 每次裁决只跑一次


async def test_suspended_run_keeps_session_active() -> None:
    store = MemoryStore()
    hook = RecordingHook("gate", HookVerdict(action="require_approval", reason="需确认"))
    model = TestModel(
        [
            _response("", tool_calls=[ToolCall(id="c1", name="add", arguments='{"a":1,"b":1}')]),
            _response("完成"),
        ]
    )
    runner = Runner(sink=ListSink(), store=store, checkpoint=MemoryCheckpoint())
    session = runner.session("s1")
    agent = _agent(model, [hook], [add])

    pending = await runner.run(agent, "算", session=session)

    assert pending.status == "pending"
    assert session.is_active  # 挂起视作活跃(§2.9):待审批期间同 session 不得再起 run
    history = await store.load("s1")
    assert any(message.role == "user" for message in history)  # 挂起仍 append 供跨 run 回溯

    result = await runner.approve(pending.run_id, "c1", agent)
    assert result is not None and result.status == "finished"
    assert session.is_active is False  # 终态释放


async def test_hook_error_does_not_break_run() -> None:
    hook = RecordingHook("broken", error=ConnectionError("策略库超时"))
    model = TestModel([_response("无工具,直接回答")])

    result = await Runner(sink=ListSink()).run(_agent(model, [hook], [add]), "随便")

    assert result.status == "finished"  # 未触发工具,策略不生效也不炸 run


@pytest.mark.parametrize("action", ["allow", "deny", "require_approval"])
def test_verdict_actions_are_the_only_three_states(action: str) -> None:
    """action 词表封闭:transform 之类的第四态在模型层即拒,不给管道留未知裁决。"""
    verdict = HookVerdict(action=action)  # type: ignore[arg-type]
    assert verdict.action == action
    with pytest.raises(ValidationError):
        HookVerdict(action="transform")  # type: ignore[arg-type]
