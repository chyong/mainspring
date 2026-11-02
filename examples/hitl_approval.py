"""T2-7 / T2-10 官方示例:审批挂起 → 人工裁决 → 从断点恢复。

运行:
    uv sync
    uv run python examples/hitl_approval.py           # 演示「批准」
    uv run python examples/hitl_approval.py --deny    # 演示「拒绝后模型改道」

场景:让 agent 给订单退款——不可逆的资金动作。`ApprovalRequired` 这个 Hook 把 `refund`
升级为 require_approval,于是 run 在**工具执行前**挂起:快照落库、待审批清单打印出来、
退款一分钱都没动。审批人裁决后从同一条快照恢复:批准则执行并回填结果,拒绝则按理由
回填 is_error,模型据此改道。

看点(每一处都在事件流里能看见):
    1) 挂起 = status="pending" 的 RunResult,message 为 None,pending 是只读清单;
    2) 挂起点在工具执行前——打印「已执行工具」时列表里没有 refund;
    3) 挂起理由随快照落库,换进程(生产上换 SQLite 后端)审批人照样读得到;
    4) 恢复不重跑 Hook:verdict 是时点决策,快照才是权威。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

from mainspring import Runner, tool
from mainspring.config import build_agent, build_run_config, build_runner, load_config_file
from mainspring.types import HookVerdict, RunContext, RunEvent, ToolCall, ToolResult

EXECUTED: list[str] = []  # 真实产生副作用的调用:挂起时必须不含 refund

PROMPT = "帮我查一下订单 A1001 的状态,然后给它退款 299 元。"


@tool
def query_order(order_id: str) -> str:
    """查询订单状态(只读)。"""
    EXECUTED.append(f"query_order({order_id})")
    return f"订单 {order_id}:已支付,金额 299 元,状态正常。"


@tool
def refund(order_id: str, amount: int) -> str:
    """给指定订单退款(不可逆的资金动作)。"""
    EXECUTED.append(f"refund({order_id}, {amount})")
    return f"订单 {order_id} 已退款 {amount} 元,预计 1-3 个工作日到账。"


class ApprovalRequired:
    """把指定工具升级为人工审批(只改 Agent.hooks,不动循环体)。"""

    name = "approval-required"

    def __init__(self, tools: set[str], reason: str) -> None:
        self.tools = tools
        self.reason = reason

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
        if call.name in self.tools:
            return HookVerdict(action="require_approval", reason=self.reason)
        return HookVerdict(action="allow")

    async def post_tool_use(self, call: ToolCall, result: ToolResult, ctx: RunContext[Any]) -> None:
        return None


class Pretty:
    """精简事件打印:示例里看事件流,不必读整行 JSON。"""

    def __init__(self) -> None:
        self.types: list[str] = []

    async def emit(self, event: RunEvent) -> None:
        self.types.append(event.type)
        detail = ""
        if event.type in ("hook", "approval_pending", "approval_resolved"):
            detail = " " + str(
                {
                    key: value
                    for key, value in event.payload.items()
                    if key in {"hook_name", "verdict", "call_id", "decision", "reason"}
                }
            )
        elif event.type == "tool_call":
            detail = f" {event.payload.get('name')}"
        elif event.type == "run_finished":
            detail = f" {event.payload.get('finish_reason')}"
        print(f"  [step {event.step_id}] {event.type}{detail}")


async def main(*, deny: bool) -> int:
    config = load_config_file(Path(__file__).resolve().parents[1] / "mainspring.yaml")
    runner: Runner = build_runner(config)
    runner.sink = Pretty()
    agent = build_agent(config, tools=[query_order, refund])
    agent.hooks = [ApprovalRequired({"refund"}, "退款是不可逆的资金动作,需人工确认订单与金额")]

    print("== 发起请求 ==")
    suspended = await runner.run(agent, PROMPT, cfg=build_run_config(config.run))

    if suspended.status != "pending":
        print(f"=> 本次模型没有触发退款工具(status={suspended.status}),重跑一次即可。")
        return 0

    print("\n== 挂起现场 ==")
    print(f"run_id     = {suspended.run_id}")
    print(f"已执行工具 = {EXECUTED}  <- 挂起发生在工具执行之前")
    for pending in suspended.pending:
        print(f"待审批调用 = {pending.call.name}({pending.call.arguments})")
        print(f"挂起理由   = {pending.reason}  <- 随快照落库,换进程也读得到")

    # 挂起现场已写进 checkpoint:这里直接读回验证;生产换 SQLite 外挂后,
    # 另一个进程也能这样读到同一条快照——审批人不必与发起 run 同进程
    snapshot = await runner.checkpoint.load_run(suspended.run_id)
    assert snapshot is not None
    print(f"快照       = status={snapshot.status} step_id={snapshot.step_id}")

    print("\n== 审批人裁决 ==")
    call_id = suspended.pending[0].call.id
    if deny:
        print("决定:拒绝(金额需财务复核)——模型应改道而不是重试退款")
        resumed = await runner.deny(suspended.run_id, call_id, agent, reason="金额需财务复核")
    else:
        print("决定:批准(已核对订单与金额)")
        resumed = await runner.approve(suspended.run_id, call_id, agent, reason="已核对订单")

    while resumed is None:  # 仍有待审批调用:多 pending 时逐个裁决
        latest = await runner.checkpoint.load_run(suspended.run_id)
        assert latest is not None and latest.pending
        next_id = latest.pending[0].call.id
        print(f"仍有 {len(latest.pending)} 个待审批调用,继续批准 {next_id}")
        resumed = await runner.approve(suspended.run_id, next_id, agent)

    print("\n== 恢复后的终态 ==")
    print(f"status={resumed.status} finish_reason={resumed.finish_reason}")
    print(f"已执行工具 = {EXECUTED}")
    if resumed.message is not None:
        print(f"回答 = {resumed.message.text_content()}")
    print(f"累计用量 = {resumed.usage.model_dump()}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="HITL 审批挂起 / 恢复演示")
    parser.add_argument("--deny", action="store_true", help="演示拒绝路径(模型改道)")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(deny=args.deny)))
