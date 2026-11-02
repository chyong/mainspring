"""workflow 运行时上下文:根 run、用量归集、handoff 传递与「委托 / 转移」两种姿势。

设计结论(T4-2 设计小节):

1. **不另起一套 runtime**:子 agent 一律走 core `Runner`,复用 Session / Hook / Tracing;
   工作流自身只持有一个根 run 标识,子 run 通过 `RunConfig.parent_run_id` 挂回根——
   这就是 OTel span 父子与 Usage 归集的唯一接缝(core 五轮复审补的注入通道);
2. **根 run 是虚拟的**:工作流不是 agent,没有自己的 run 循环;`root_run_id = wf_<hex>`
   只出现在子事件的 `parent_run_id` 里,OTel 侧据此合成根 span;
3. **用量归集是并发安全的**:fan-out 分支同时回填写用量,统一走 `add_usage` 的锁,
   最后 `Usage.merge` 到根结果——不允许各分支自己记小账;
4. **agents-as-tools = 委托取结果**:专家独立新鲜会话、只带自己的工具面,结论文本回主线;
5. **handoff = 控制权转移**:工具只登记「要交给谁 + 带什么话」,由编排层真正执行目标
   并**丢弃调用者的终答**——这是与委托的实质区别,不是同一个机制的两种叫法。
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from hashlib import sha1
from typing import Any

from mainspring.agent import Agent
from mainspring.runner import Runner
from mainspring.session import Session
from mainspring.tool import Tool
from mainspring.types import RunConfig, RunResult, ToolSpec, Usage
from pydantic import BaseModel, ConfigDict, create_model

__all__ = [
    "WorkflowContext",
    "WorkflowError",
    "WorkflowResult",
    "agent_as_tool",
    "current_context",
    "handoff_tool",
    "reset_context",
    "set_context",
    "text_of",
    "with_tools",
]

_CURRENT_CONTEXT: ContextVar[WorkflowContext | None] = ContextVar(
    "mainspring_workflow_context", default=None
)


def set_context(ctx: WorkflowContext) -> Token[WorkflowContext | None]:
    """把当前工作流上下文挂到 contextvar(编排层负责 set / reset)。"""
    return _CURRENT_CONTEXT.set(ctx)


def reset_context(token: Token[WorkflowContext | None]) -> None:
    """恢复进入编排前的 contextvar 值。"""
    _CURRENT_CONTEXT.reset(token)


def current_context() -> WorkflowContext:
    """工具侧取当前工作流上下文:不在编排内调用直接报错,而不是静默降级。"""
    ctx = _CURRENT_CONTEXT.get()
    if ctx is None:
        raise WorkflowError("当前不在 workflow / supervisor 执行中,拿不到工作流上下文")
    return ctx


class WorkflowError(RuntimeError):
    """编排错误:未知节点 / 循环超限 / 子 agent 挂起 / 并行分支失败。"""


@dataclass
class WorkflowResult:
    """一次工作流的出口:根 run 标识 + 最终输出 + 归集用量。"""

    run_id: str
    output: Any
    state: dict[str, Any]
    usage: Usage
    node_outputs: dict[str, Any] = field(default_factory=dict)
    agent_run_ids: list[str] = field(default_factory=list)
    handoffs: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class WorkflowContext:
    """工作流单次运行的共享上下文(根 run、用量、handoff 登记)。

    生命周期:每次 Workflow.run / Supervisor.run 新建一个,工作流结束即弃,不可跨工作流
    复用。用量并入只走 `add_usage`(锁内 merge);handoff 是单槽而非队列——同一节点内多次
    `request_handoff` 只保留最后一次,编排层 `consume_handoff` 取走即清空。
    """

    runner: Runner
    root_run_id: str = field(default_factory=lambda: f"wf_{uuid.uuid4().hex}")
    deps: Any = None
    usage: Usage = field(default_factory=Usage)
    node_outputs: dict[str, Any] = field(default_factory=dict)
    agent_run_ids: list[str] = field(default_factory=list)
    handoffs: list[tuple[str, str]] = field(default_factory=list)
    _usage_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _handoff: tuple[Agent, str] | None = field(default=None, init=False, repr=False)

    async def add_usage(self, usage: Usage) -> None:
        """并发安全地把子 run 用量并入根。"""
        async with self._usage_lock:
            self.usage = self.usage.merge(usage)

    def request_handoff(self, target: Agent, message: str) -> None:
        """登记控制权转移(由 handoff 工具调用,编排层执行)。"""
        self._handoff = (target, message)

    def consume_handoff(self) -> tuple[Agent, str] | None:
        """取出并清空 handoff 请求。"""
        pending, self._handoff = self._handoff, None
        return pending


async def run_child(
    ctx: WorkflowContext,
    agent: Agent,
    value: str,
    *,
    deps: Any = None,
    session: Session | None = None,
) -> RunResult:
    """执行一个子 agent run:挂到根 run 下,并把用量并入根。

    run_id 登记进 ctx.agent_run_ids;结果为 pending(挂起待审批)直接抛 WorkflowError——
    工作流 v1 不自动推进审批,宁可显式失败也不静默挂住编排。
    """
    result = await ctx.runner.run(
        agent,
        value,
        deps=ctx.deps if deps is None else deps,
        cfg=RunConfig(parent_run_id=ctx.root_run_id),
        session=session,
    )
    await ctx.add_usage(result.usage)
    ctx.agent_run_ids.append(result.run_id)
    if result.status == "pending":
        raise WorkflowError(
            f"子 agent {agent.name} 挂起待审批(run_id={result.run_id});工作流 v1 不自动推进审批"
        )
    return result


def text_of(result: RunResult) -> str:
    """子 run → 干净文本:结构化输出优先,否则助手消息正文。"""
    if result.output is not None:
        if isinstance(result.output, BaseModel):
            return result.output.model_dump_json()
        if isinstance(result.output, str):
            return result.output
        return json.dumps(result.output, ensure_ascii=False, default=str)
    if result.message is None:
        return ""
    return result.message.text_content()


def with_tools(agent: Agent, extra: list[Tool]) -> Agent:
    """返回带附加工具的 agent 副本(Agent 是声明对象,不改原实例)。"""
    if not extra:
        return agent
    return agent.model_copy(update={"tools": [*agent.tools, *extra]})


def agent_as_tool(
    agent: Agent,
    ctx: WorkflowContext | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
) -> Tool:
    """agents-as-tools:把专家封装成工具,**委托取结果**(专家独立会话、只带自己的工具)。

    调用者的 run 继续存在;专家结论以普通工具结果回填主线,上下文互不污染。
    `ctx` 省略时在工具调用瞬间从 contextvar 取当前工作流上下文。
    """
    args_model, spec = _task_contract(
        name or f"consult_{_safe_name(agent.name)}",
        description or f"咨询专家 {agent.name},返回其结论(独立上下文)",
    )

    async def delegate(task: str) -> str:
        result = await run_child(ctx or current_context(), agent, task)
        return text_of(result)

    return Tool(spec=spec, func=delegate, params_model=args_model)


def handoff_tool(
    target: Agent,
    ctx: WorkflowContext | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
) -> Tool:
    """handoff 工具:只登记转移请求,不执行目标——执行权归编排层(控制权真正交出去)。"""
    args_model, spec = _task_contract(
        name or f"transfer_to_{_safe_name(target.name)}",
        description or f"把控制权交给 {target.name}(携带任务上下文,本 agent 终答作废)",
    )

    async def transfer(task: str) -> str:
        (ctx or current_context()).request_handoff(target, task)
        return f"控制权已转交给 {target.name};等待其结论,本 agent 不再作答。"

    return Tool(spec=spec, func=transfer, params_model=args_model)


def _task_contract(name: str, description: str) -> tuple[type[BaseModel], ToolSpec]:
    """委托 / 转移工具的公共参数契约:单一 task 字符串。"""
    model: type[BaseModel] = create_model(  # type: ignore[call-overload]
        "TaskArgs",
        __config__=ConfigDict(extra="forbid"),
        task=(str, ...),
    )
    schema = model.model_json_schema()
    schema.pop("title", None)
    schema.setdefault("type", "object")
    spec = ToolSpec(
        name=_safe_name(name), description=description, parameters=schema, timeout=300.0
    )
    return model, spec


def _safe_name(name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", name) or "agent"
    if len(safe) <= 64:
        return safe
    digest = sha1(safe.encode("utf-8")).hexdigest()[:8]
    return f"{safe[:55]}_{digest}"
