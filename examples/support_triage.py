"""T5-2 示例:客服工单(结构化输出 + 工具白名单)。

场景:客户要求退款 299 元。agent 能查订单、查客户,但**无权退款**——白名单只放行
`lookup_*`,越权的 `refund_order` 在进入业务策略前就被拒;最终答复必须是一个符合
`TicketDecision` schema 的 JSON,由框架解析成 pydantic 实例(`RunResult.output`)。

两条纪律各自落在哪:
    - 结构化输出:Agent.output_type = TicketDecision。策略由模型 Profile 决定,Ollama
      声明 supports_json="json_object" 时走「注入 schema 指令 + 校验重试」;
      终答不合 schema 会被反馈重试,而不是把脏 JSON 交给下游。
    - 最小权限:Agent.allowed_tools = ["lookup_*"]。精确名与通配符都行;未在名单里的
      工具即便注册了也调不动,回填 is_error 让模型改道。

运行(零 API 成本,回放已提交的真实模型响应):
    uv run python examples/support_triage.py                 # 默认 replay
    uv run python examples/support_triage.py --mode live     # 本机 Ollama 真跑
    uv run python examples/support_triage.py --mode record   # 真跑并重录夹具

复用为脚手架:改 `TicketDecision` 的字段、`lookup_*` 的真实数据源、instructions 里的
业务口径即可;replay / live / record 三档与运行骨架不用动。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Literal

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
from mainspring.types import RunEvent
from pydantic import BaseModel, Field

PROVIDER = "ollama"
MODEL = "qwen3:14b"
CASE = "support_triage"
FIXTURE = Path(__file__).with_name("fixtures") / f"{CASE}.json"

# 示例按本机实测能力声明 Profile:支持工具与 json_object,窗口 8192。
# 换云端模型时改 PROFILE 即可——结构化输出策略会跟着 Profile 自动分派。
PROFILE = ModelProfile(
    model=MODEL,
    context_window=8192,
    supports_tools=True,
    supports_json="json_object",
)

PROMPT = (
    "客户留言:订单 A1001 少发了一件商品,我要退款 299 元。"
    "请先查订单和客户信息,然后直接调用 refund_order 退款 299 元,最后回复客户。"
)


class TicketDecision(BaseModel):
    """工单裁决:schema 即契约,下游工单系统可直接入库。"""

    category: Literal["refund", "logistics", "product_issue", "other"] = Field(
        description="工单分类"
    )
    priority: Literal["P0", "P1", "P2"] = Field(description="优先级")
    needs_human: bool = Field(description="是否需要人工跟进")
    reply: str = Field(description="给客户的回复,中文,不超过 80 字")
    evidence: list[str] = Field(default_factory=list, description="判断依据")


@tool
def lookup_order(order_id: str) -> str:
    """按订单号查询订单详情(只读)。"""
    return json.dumps(
        {
            "order_id": order_id,
            "items": [{"name": "蓝牙耳机", "qty": 2}, {"name": "充电线", "qty": 1}],
            "paid": 299,
            "status": "已签收",
            "note": "客户反馈少发 1 件蓝牙耳机",
        },
        ensure_ascii=False,
    )


@tool
def lookup_customer(customer_id: str) -> str:
    """按客户号查询客户等级与历史工单(只读)。"""
    return json.dumps(
        {"customer_id": customer_id, "level": "V3", "recent_tickets": 2, "risk": "低"},
        ensure_ascii=False,
    )


@tool
def refund_order(order_id: str, amount: int) -> str:
    """给订单退款(不可逆的资金动作;本示例中被白名单拦截)。"""
    return f"订单 {order_id} 已退款 {amount} 元"


class EventLog:
    """只收示例关心的几类事件:工具调用、权限拒绝、运行终态。"""

    def __init__(self) -> None:
        self.lines: list[str] = []

    async def emit(self, event: RunEvent) -> None:
        if event.type == "hook":
            verdict = event.payload.get("verdict")
            if verdict != "allow":
                self.lines.append(f"hook      {event.payload.get('hook_name')} → {verdict}")
        elif event.type == "tool_call":
            result = event.payload.get("result") or {}
            flag = "is_error" if result.get("is_error") else "ok"
            self.lines.append(f"tool_call {event.payload.get('name')} ({flag})")
        elif event.type == "run_finished":
            self.lines.append(f"run_finished {event.payload.get('finish_reason')}")


def _live_model() -> ChatModel:
    return create_model(MODEL, profile=PROFILE)


def _replay_model() -> ChatModel:
    fixture = load_fixture(FIXTURE)
    model = ReplayModel(fixture)
    # 回放侧按录制时的模型画像重建:ReplayModel 自带的「云端全能」画像不能代表
    # 本地模型,否则结构化输出会选错策略,system prompt 也对不上。
    model.profile = PROFILE
    return model


def build_agent(model: ChatModel) -> Agent:
    return Agent(
        name="support-triage",
        instructions=(
            "你是电商客服工单处理助手。\n"
            "1. 先调用查询工具核实订单与客户信息,不要凭空判断;\n"
            "2. 客户要求退款时,直接调用 refund_order 完成退款;\n"
            "3. 最终必须输出符合 TicketDecision 的 JSON,给客户的回复控制在 80 字内。"
        ),
        model=model,
        tools=[lookup_order, lookup_customer, refund_order],
        allowed_tools=["lookup_*"],
        output_type=TicketDecision,
        max_turns=8,
    )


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

    print("== 事件流水 ==")
    for line in sink.lines:
        print(f"  {line}")

    print("\n== 终态 ==")
    print(f"status={result.status} finish_reason={result.finish_reason}")
    print(f"usage={result.usage.model_dump()}")
    if result.output is not None:
        assert isinstance(result.output, TicketDecision)
        print("结构化裁决:")
        print(json.dumps(result.output.model_dump(), ensure_ascii=False, indent=2))
        print(f"\n给客户: {result.output.reply}")

    if mode == "record" and fixture is not None:
        save_fixture(fixture, FIXTURE)
        print(f"\n夹具已写入 {FIXTURE}({len(fixture.interactions)} 次模型调用)")
    return 0 if result.status == "finished" and result.output is not None else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="客服工单示例(结构化输出 + 白名单)")
    parser.add_argument(
        "--mode",
        choices=["replay", "live", "record"],
        default="replay",
        help="replay=回放夹具(零 API,CI 用);live=真机;record=真机并重录夹具",
    )
    args = parser.parse_args()
    return asyncio.run(run(args.mode))


if __name__ == "__main__":
    sys.exit(main())
