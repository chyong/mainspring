"""T4-2:workflow 外挂(条件路由 / 并行 fan-out / 委托 / handoff / supervisor)。

覆盖验收:复用 core Session/Hook/Tracing;子 agent 上下文隔离;fan-out 50 并发不丢结果;
parent_run_id 注入 + Usage 归集到根 run。
"""

from __future__ import annotations

import asyncio
import io
import json
from typing import Any

import pytest
from mainspring.agent import Agent
from mainspring.hooks import Hook
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring.session import Session
from mainspring.tool import tool
from mainspring.tracing import ConsoleSink
from mainspring.types import HookVerdict, Message, ModelResponse, ToolCall, Usage

# 可选外挂缺失即整文件跳过:依赖用 importorskip 表达,CI 不再手写 --ignore 名单
pytest.importorskip("mainspring_workflow", reason="缺 mainspring-workflow 外挂")
from mainspring_workflow import (
    FunctionNode,
    Supervisor,
    Workflow,
    WorkflowError,
    agent_as_tool,
)


def _runner(stream: io.StringIO | None = None) -> Runner:
    return Runner(sink=ConsoleSink(stream=stream or io.StringIO()))


def _final(text: str, usage: Usage | None = None) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text),
        usage=usage or Usage(),
        finish_reason="stop",
    )


def _call(name: str, arguments: dict[str, Any], usage: Usage | None = None) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            tool_calls=[ToolCall(id=f"call_{name}", name=name, arguments=json.dumps(arguments))],
        ),
        usage=usage or Usage(),
        finish_reason="tool_calls",
    )


async def test_conditional_edge_routes_without_running_other_branch() -> None:
    """条件路由只走命中分支:未命中分支零模型调用——不是「都跑一遍再挑结果」,
    那样路由就没有成本意义。
    """
    math_model = TestModel([_final("2")])
    chat_model = TestModel([_final("闲聊")])
    math_agent = Agent(name="math", instructions="数学", model=math_model)
    chat_agent = Agent(name="chat", instructions="闲聊", model=chat_model)

    wf = Workflow(runner=_runner())
    wf.add_function(
        "classify",
        lambda state: "math" if "1+1" in state["input"] else "chat",
        output_key="route",
    )
    wf.add_agent(chat_agent)
    wf.add_agent(math_agent)
    wf.add_conditional_edge("classify", lambda state: state["route"])

    result = await wf.run("1+1 等于几?")
    assert result.output == "2"
    assert math_model.call_count == 1
    assert chat_model.call_count == 0


async def test_child_runs_carry_parent_run_id_and_usage_aggregates() -> None:
    """子 run 血缘与归集:每个子 run 的 parent_run_id 都指向 workflow 的根 run_id,
    usage 逐级累加到根;run_started 事件的 run_id 集合与 agent_run_ids 对账
    ——血缘断了的分布式追踪等于没追踪。
    """
    stream = io.StringIO()
    runner = _runner(stream)
    usage = Usage(input_tokens=10, output_tokens=5)
    first = Agent(name="first", instructions="一步", model=TestModel([_final("初稿", usage)]))
    second = Agent(name="second", instructions="二步", model=TestModel([_final("终稿", usage)]))

    wf = Workflow(runner=runner)
    wf.add_agent(first, output_key="draft")
    wf.add_agent(second, input_fn=lambda state: state["draft"])

    result = await wf.run("写文案")
    assert result.output == "终稿"
    assert len(result.agent_run_ids) == 2
    assert result.usage == Usage(input_tokens=20, output_tokens=10)
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert events
    assert {event["parent_run_id"] for event in events} == {result.run_id}
    started = [event for event in events if event["type"] == "run_started"]
    assert {event["run_id"] for event in started} == set(result.agent_run_ids)


async def test_workflow_reuses_session_hook_and_tracing() -> None:
    """外挂复用 core 三件套:Session 历史由 core Runner 落库、Hook 管道原样拦截工具、
    事件照发既有 sink——工作流不另建持久化 / 钩子 / 事件通道,
    否则同一 agent 在 workflow 与直接 run 下行为分叉。
    """
    stream = io.StringIO()
    runner = _runner(stream)
    session = Session("wf-session", runner.store)
    calls: list[str] = []

    class Recorder:
        name = "recorder"

        async def pre_tool_use(self, call: ToolCall, ctx: Any) -> HookVerdict:
            calls.append(call.name)
            return HookVerdict(action="allow")

        async def post_tool_use(self, call: ToolCall, result: Any, ctx: Any) -> None:
            return None

    recorder: Hook = Recorder()

    @tool
    def echo(text: str) -> str:
        """回显文本"""
        return text

    model = TestModel([_call("echo", {"text": "hi"}), _final("完成")])
    agent = Agent(
        name="sess",
        instructions="用工具",
        model=model,
        tools=[echo],
        hooks=[recorder],
    )

    wf = Workflow(runner=runner)
    wf.add_agent(agent, session=session)
    result = await wf.run("跑一下")

    assert result.output == "完成"
    assert calls == ["echo"]
    history = await session.load()
    assert history  # Session 持久化由 core Runner 负责,工作流不另建一套
    assert any(
        event["type"] == "tool_call" for event in map(json.loads, stream.getvalue().splitlines())
    )


async def test_fan_out_50_concurrent_without_losing_results() -> None:
    """50 路并行不丢结果,且 barrier 证明真并发(同时在途峰值 = party):
    并发度被悄悄降成串行时,barrier 会让分支互相等死,峰值对不上。
    """
    party = 50
    barrier = asyncio.Barrier(party)
    state_lock = asyncio.Lock()
    counters = {"current": 0, "max": 0}

    def make_branch(index: int) -> FunctionNode:
        async def branch(_state: dict[str, Any]) -> int:
            async with state_lock:
                counters["current"] += 1
                counters["max"] = max(counters["max"], counters["current"])
            await barrier.wait()
            async with state_lock:
                counters["current"] -= 1
            return index

        return FunctionNode(f"branch-{index}", branch)

    wf = Workflow(runner=_runner())
    wf.add_parallel(
        "gather",
        [make_branch(index) for index in range(party)],
        sorted,
        max_concurrency=party,
    )
    result = await wf.run("并发")
    assert result.output == list(range(party))
    assert counters["max"] == party


async def test_agents_as_tools_isolates_context_and_returns_clean_conclusion() -> None:
    """agent_as_tool 的上下文隔离:专家子 agent 只看到自己的工具面,拿不到父 agent 的
    委托工具——嵌套若互相暴露会形成工具环,委托深度也失控。
    """

    @tool
    def expert_tool() -> str:
        """专家私有工具"""
        return "内部细节"

    expert_model = TestModel([_final("专家结论:42")])
    expert = Agent(
        name="expert",
        instructions="只负责专家问题",
        model=expert_model,
        tools=[expert_tool],
    )
    expert_as_tool = agent_as_tool(expert)

    parent_model = TestModel(
        [_call(expert_as_tool.spec.name, {"task": "算一下"}), _final("主线:42")]
    )
    parent = Agent(
        name="parent",
        instructions="主管",
        model=parent_model,
        tools=[expert_as_tool],
    )

    wf = Workflow(runner=_runner())
    wf.add_agent(parent)
    result = await wf.run("请专家算 42")
    assert result.output == "主线:42"
    # 专家只看到自己的工具面,看不到父 agent 的委托工具
    assert [spec.name for spec in expert_model.last_call.tools] == ["expert_tool"]


async def test_handoff_transfers_control_and_discards_caller_answer() -> None:
    """handoff 是控制权转移:转交后 caller 本轮的终答作废(不能两份结论都进输出),
    输出取接手方的结论;handoffs 记录转移路径供复盘。
    """
    expert = Agent(name="expert", instructions="接手", model=TestModel([_final("专家接手结论")]))
    caller = Agent(
        name="caller",
        instructions="转交",
        model=TestModel(
            [
                _call("transfer_to_expert", {"task": "帮我处理"}),
                _final("我马上转交(这句应被丢弃)"),
            ]
        ),
    )

    wf = Workflow(runner=_runner())
    wf.add_agent(caller, handoff_targets=[expert])
    result = await wf.run("开始")

    assert result.output == "专家接手结论"
    assert result.handoffs == [("caller", "expert")]
    assert len(result.agent_run_ids) == 2


async def test_supervisor_handoff_then_finishes() -> None:
    """supervisor 编排闭环:委派 → worker 执行 → 回收结论 → supervisor 终答。
    rounds / worker_runs / exhausted 三个观测口径都要对得上,
    上层调度决策全靠它们。
    """
    worker = Agent(name="worker", instructions="执行", model=TestModel([_final("已处理完成")]))
    supervisor = Agent(
        name="boss",
        instructions="调度",
        model=TestModel(
            [
                _call("transfer_to_worker", {"task": "处理这件事"}),
                _final("转交中(本轮终答作废)"),
                _final("全部完成"),
            ]
        ),
    )

    result = await Supervisor(supervisor, [worker], runner=_runner()).run("拆解任务")
    assert result.output == "全部完成"
    assert result.worker_runs == [("worker", "已处理完成")]
    assert result.handoffs == [("boss", "worker")]
    assert result.rounds == 2
    assert result.exhausted is False


async def test_workflow_cycle_guard_raises() -> None:
    """步数上限兜底图死循环:超限报 WorkflowError 而不是挂死——
    图是用户拼的,框架必须假设它会转圈。
    """

    def bump(state: dict[str, Any]) -> int:
        state["n"] = state.get("n", 0) + 1
        return state["n"]

    wf = Workflow(runner=_runner(), max_steps=3)
    wf.add_function("loop", bump)
    wf.add_conditional_edge("loop", lambda state: "loop")

    with pytest.raises(WorkflowError, match="死循环"):
        await wf.run("x")


async def test_unknown_edge_is_rejected_before_execution() -> None:
    """图完整性在执行前校验:指向不存在节点的边直接拒绝,不在跑到一半时才炸。"""
    wf = Workflow(runner=_runner())
    wf.add_function("a", lambda state: "a")
    wf.add_edge("a", "ghost")
    with pytest.raises(WorkflowError, match="不存在的节点"):
        await wf.run("x")


async def test_parallel_branch_failure_is_wrapped() -> None:
    """分支异常包装成 WorkflowError(带分支名)上抛:不让裸异常穿透 fan-out 边界,
    否则调用方无法区分「哪一路、什么层面」失败。
    """

    def boom(state: dict[str, Any]) -> None:
        raise RuntimeError("branch boom")

    wf = Workflow(runner=_runner())
    wf.add_parallel("bad", [FunctionNode("ok", lambda state: 1), FunctionNode("boom", boom)], sum)
    with pytest.raises(WorkflowError, match="分支失败"):
        await wf.run("x")


async def test_agent_node_pending_run_is_rejected() -> None:
    """子 agent 挂起(审批)时工作流显式报错,而不是把 pending 当结论。"""

    class Approval:
        name = "approval"

        async def pre_tool_use(self, call: ToolCall, ctx: Any) -> Any:
            return HookVerdict(action="require_approval", reason="需人工")

        async def post_tool_use(self, call: ToolCall, result: Any, ctx: Any) -> None:
            return None

    @tool
    def write(text: str) -> str:
        """写"""
        return text

    agent = Agent(
        name="需要审批",
        instructions="x",
        model=TestModel([_call("write", {"text": "data"})]),
        tools=[write],
        hooks=[Approval()],
    )
    wf = Workflow(runner=_runner())
    wf.add_agent(agent)
    with pytest.raises(WorkflowError, match="挂起待审批"):
        await wf.run("x")
