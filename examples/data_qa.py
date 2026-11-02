"""T5-2 示例:数据问答(只读查询 + HITL 审批)。

场景:分析师让 agent 统计 Q3 销售额,并顺手清理临时表。查数只读、随问随查;清理
临时表是不可逆动作,所以被 `ApprovalRequired` Hook 升级为 require_approval——run 在
**工具执行前**挂起,快照落库、待审批清单打印出来,临时表一个字节都没删。人工裁决后
从同一条快照恢复。

两件事各落在哪:
    - HITL:Hook 只返回 `HookVerdict(action="require_approval")`,Runner 负责挂起;
      `RunResult.status="pending"` + `pending` 是只读清单,决策不写死在循环里。
    - 恢复:批准则执行并回填工具结果,拒绝则按理由回填 is_error(模型改道),
      两者都不重跑 Hook——verdict 是时点决策,快照才是权威。

运行(零 API 成本,回放已提交的真实模型响应):
    uv run python examples/data_qa.py                 # 默认 replay(走「批准」路径)
    uv run python examples/data_qa.py --mode live     # 本机 Ollama 真跑
    uv run python examples/data_qa.py --mode record   # 真跑并重录夹具

复用为脚手架:把 `query_sales` 接真实数仓,把 `purge_temp_table` 换成你的高危动作,
改 `ApprovalRequired.tools` 名单即可;生产上把 Runner 的 checkpoint 换成 SQLite 外挂,
审批人就能在另一个进程里裁决。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

from mainspring import Agent, Runner, tool
from mainspring.model import ChatModel, ModelProfile
from mainspring.providers.ollama import create_model
from mainspring.testing import (
    RecordingModel,
    ReplayModel,
    load_fixture,
    new_fixture,
    save_fixture,
)
from mainspring.types import HookVerdict, RunContext, RunEvent, RunResult, ToolCall, ToolResult

PROVIDER = "ollama"
MODEL = "qwen3:14b"
CASE = "data_qa"
FIXTURE = Path(__file__).with_name("fixtures") / f"{CASE}.json"

PROFILE = ModelProfile(
    model=MODEL,
    context_window=8192,
    supports_tools=True,
)

PROMPT = (
    "请统计 Q3 华东和华南两个大区的销售额,分别查数;"
    "统计完成后调用 purge_temp_table 清理临时表 tmp_q3。"
)


@tool
def query_sales(quarter: str, region: str) -> str:
    """按季度与大区查询销售额(只读)。"""
    rows = {
        ("Q3", "华东"): "华东 Q3 销售额 1,284 万元,环比 +6.2%",
        ("Q3", "华南"): "华南 Q3 销售额 968 万元,环比 +3.8%",
    }
    return rows.get((quarter, region), f"无数据:{quarter} / {region}")


@tool
def purge_temp_table(name: str) -> str:
    """删除临时表(不可逆;本示例要求人工审批)。"""
    return f"临时表 {name} 已删除(VACUUM 完成)"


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


class EventLog:
    """收集事件:只读查询、审批挂起 / 裁决、清理动作。"""

    def __init__(self) -> None:
        self.lines: list[str] = []

    async def emit(self, event: RunEvent) -> None:
        if event.type == "hook" and event.payload.get("verdict") != "allow":
            self.lines.append(f"hook      {event.payload.get('hook_name')} → require_approval")
        elif event.type == "approval_pending":
            self.lines.append(f"挂起      待审批 {event.payload.get('call_id')}")
        elif event.type == "approval_resolved":
            self.lines.append(f"裁决      {event.payload.get('decision')}")
        elif event.type == "tool_call":
            self.lines.append(f"tool_call {event.payload.get('name')}")


def _live_model() -> ChatModel:
    return create_model(MODEL, profile=PROFILE)


def _replay_model() -> ChatModel:
    model = ReplayModel(load_fixture(FIXTURE))
    model.profile = PROFILE  # 按录制时的模型画像重建,回放与录制才是同一份对话
    return model


def build_agent(model: ChatModel) -> Agent:
    return Agent(
        name="data-qa",
        instructions=(
            "你是数据分析助手。查数用 query_sales,按用户要求逐个大区查;"
            "需要清理临时表时调用 purge_temp_table。拿到数据后用中文给出小结。"
        ),
        model=model,
        tools=[query_sales, purge_temp_table],
        hooks=[ApprovalRequired({"purge_temp_table"}, "删除临时表不可逆,需人工确认表名")],
        max_turns=6,
    )


async def _approve_all(runner: Runner, result: RunResult, agent: Agent) -> RunResult:
    """逐个批准 pending 调用;多 pending 时每次只裁决一个,全部 resolved 才恢复。"""
    resumed: RunResult | None = None
    while resumed is None:
        assert result.run_id is not None
        latest = await runner.checkpoint.load_run(result.run_id)
        if latest is None or not latest.pending:
            break
        for pending in latest.pending:
            print(f"  待审批: {pending.call.name}({pending.call.arguments})")
            print(f"  挂起理由: {pending.reason}")
            resumed = await runner.approve(
                result.run_id, pending.call.id, agent, reason="已核对表名与备份"
            )
            if resumed is not None:
                break
    if resumed is None:
        raise RuntimeError("审批后仍未恢复(没有 pending 可裁决)")
    return resumed


async def run(mode: str) -> int:
    # 三档复用同一套骨架:replay 回放夹具(零 API,CI 可跑);live 直连本机 Ollama;
    # record 在 live 外再包一层 RecordingModel,跑完把真实响应存成新夹具
    fixture = None
    if mode == "replay":
        model = _replay_model()
    else:
        model = _live_model()
        fixture = new_fixture(provider=PROVIDER, model=MODEL, case=CASE)
        model = RecordingModel(model, fixture)

    sink = EventLog()
    runner = Runner(sink=sink)
    agent = build_agent(model)

    result = await runner.run(agent, PROMPT)
    if result.status != "pending":
        print(f"模型没有触发高危动作(status={result.status}),换个说法重跑即可")
        return 1

    print("== 挂起现场(工具尚未执行)==")
    print(f"run_id={result.run_id}")
    for line in sink.lines:
        print(f"  {line}")

    print("\n== 人工裁决 ==")
    mark = len(sink.lines)
    resumed = await _approve_all(runner, result, agent)
    for line in sink.lines[mark:]:
        print(f"  {line}")

    print("\n== 恢复后的终态 ==")
    print(f"status={resumed.status} finish_reason={resumed.finish_reason}")
    print(f"usage={resumed.usage.model_dump()}")
    if resumed.message is not None:
        print("\n回答:")
        print(resumed.message.text_content())

    if mode == "record" and fixture is not None:
        save_fixture(fixture, FIXTURE)
        print(f"\n夹具已写入 {FIXTURE}({len(fixture.interactions)} 次模型调用)")
    return 0 if resumed.status == "finished" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="数据问答示例(只读查询 + HITL 审批)")
    parser.add_argument(
        "--mode",
        choices=["replay", "live", "record"],
        default="replay",
        help="replay=回放夹具(零 API,CI 用);live=真机;record=真机并重录夹具",
    )
    return asyncio.run(run(parser.parse_args().mode))


if __name__ == "__main__":
    sys.exit(main())
