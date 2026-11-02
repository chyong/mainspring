"""T3-8 官方示例:prompt cache 到底省了多少钱(零 API key)。

运行:
    uv sync
    uv run python examples/prompt_cache.py

这个脚本回答一个问题:**同样 5 次调用、同样的 prompt,开缓存和不开差多少?**

做法:起一个本地假端点(httpx.MockTransport,不出网、不需要任何 key),它按
「请求前缀是否与已落盘的前缀逐字节一致」判定命中——这正是 OpenAI / DeepSeek / Qwen
隐式缓存的机制(Anthropic 要显式断点,但判据一样:命中靠**逐字节一致的前缀**)。

两个场景各 5 次调用,**消息形状完全一致**,唯一的差别是前缀稳不稳:

    场景 A  5 次调用的 system 逐字节相同 → 第 1 次预热,第 2 次起全命中;
    场景 B  每次 system 尾部带一个唯一值(时间戳 / 请求 id / 用户名,反模式)→
            前缀永远对不上,一次都命中不了。

两边成本因此可以直接比:省下的就是缓存的钱,不含任何别的变量。

命中数全部来自厂商响应的 usage,经 T3-8 口径归一后落到 `Usage.cache_read_tokens`,
命中率读 `Usage.cache_hit_rate`。价格表在文件顶部,写的是示例值(¥/百万 token);
厂商调价很勤,真实成本以官网为准——这里示范的是算式,算式不随价格变。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from mainspring import Agent, Runner
from mainspring.model import ModelProfile, Provider
from mainspring.providers._openai_compat import OpenAICompatibleModel
from mainspring.tokens import CharEstimateCounter
from mainspring.types import RunEvent, Usage

# 示例价格(¥ / 百万 token):仅用于演示算式,实际价格以厂商官网为准
PRICES = {"input": 2.0, "cache_read": 0.2, "output": 3.0}

CALLS = 5  # 两个场景都是 5 次调用,只有前缀稳定性不同
COUNTER = CharEstimateCounter()

# 一段够长的常量:真实项目里的 system 往往就是这么长,缓存才有意义
MANUAL = "你是资料检索助手,遵守以下操作手册:\n" + "\n".join(
    f"{index}. 规则{index}:先确认关键词再检索,一次只查一件事,拿不到结果就换关键词。"
    for index in range(1, 13)
)


def cost_of(usage: Usage) -> float:
    """按「命中 / 未命中」两种单价算这一份用量的钱(元)。"""
    return (
        usage.input_tokens * PRICES["input"]
        + usage.cache_read_tokens * PRICES["cache_read"]
        + usage.output_tokens * PRICES["output"]
    ) / 1_000_000


def cost_without_cache(usage: Usage) -> float:
    """对照组:同一份用量如果一次都没命中(全部按未命中价计费)。"""
    return (
        (usage.input_tokens + usage.cache_read_tokens + usage.cache_creation_tokens)
        * PRICES["input"]
        + usage.output_tokens * PRICES["output"]
    ) / 1_000_000


class FakeCachingEndpoint:
    """模拟「按请求前缀落盘」的隐式缓存端点(DeepSeek 语义的简化版)。

    简化之处:真实服务端按 token 段切前缀、有 TTL、命中尽力而为;这里只认「上一次
    请求的全部消息」这一个前缀单元。判定规则简化了,**但触发条件一点没简化**——
    必须逐字节一致,多一个字符都不命中。演示的就是这条纪律。
    """

    def __init__(self) -> None:
        self.persisted: list[dict[str, Any]] | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        messages: list[dict[str, Any]] = json.loads(request.content)["messages"]
        prompt_tokens = _count_wire(messages)
        hit = 0
        if self.persisted is not None and messages[: len(self.persisted)] == self.persisted:
            hit = _count_wire(self.persisted)
        self.persisted = list(messages)

        usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": 60,  # 每次输出按 60 token 计,让两侧成本拉得开
            # DeepSeek 口吻:输入拆成 hit + miss,进 Usage 前由方言层折减
            "prompt_cache_hit_tokens": hit,
            "prompt_cache_miss_tokens": prompt_tokens - hit,
        }
        message = {"role": "assistant", "content": "查完了,结论如下……"}
        return httpx.Response(
            200,
            json={"choices": [{"message": message, "finish_reason": "stop"}], "usage": usage},
        )


def _count_wire(messages: list[dict[str, Any]]) -> int:
    """把线上消息按字节量估成 token(与框架内 CharEstimateCounter 同源)。"""
    return COUNTER.count(json.dumps({"messages": messages}, ensure_ascii=False))


class StepLogger:
    """只收 llm_call,把每次调用的用量按顺序攒下来。"""

    def __init__(self) -> None:
        self.usages: list[Usage] = []

    async def emit(self, event: RunEvent) -> None:
        if event.type == "llm_call":
            self.usages.append(Usage.model_validate(event.payload["usage"]))


def build_agent(
    handler: Callable[[httpx.Request], httpx.Response], *, name: str, instructions: str
) -> Agent:
    # 假端点通过 transport 注入:请求不出网,「前缀一致才命中」的判定全在本进程内
    model = OpenAICompatibleModel(
        profile=ModelProfile(
            model="demo-model",
            context_window=65536,
            supports_prompt_cache=True,
        ),
        provider=Provider(name="deepseek", base_url="https://api.example.com/v1"),
        transport=httpx.MockTransport(handler),
    )
    return Agent(name=name, model=model, instructions=instructions)


async def call_times(endpoint: FakeCachingEndpoint, *, suffix: Callable[[int], str]) -> list[Usage]:
    """同一份 system 连调 CALLS 次;`suffix(i)` 决定第 i 次是否往 system 里掺易变内容。"""
    usages: list[Usage] = []
    for index in range(1, CALLS + 1):
        # 每次调用独立建 Agent,模拟「新请求」(跨会话复用同一段 system 的常见形态)
        agent = build_agent(
            endpoint.handle, name=f"cache-demo-{index}", instructions=f"{MANUAL}{suffix(index)}"
        )
        logger = StepLogger()
        await Runner(sink=logger).run(agent, "帮我查一下年假政策")
        usages.extend(logger.usages)
    return usages


def report(title: str, usages: list[Usage]) -> tuple[float, float]:
    total = Usage()
    for usage in usages:
        total = total.merge(usage)
    print(f"\n{title}")
    print("  调用  输入(未命中)  输入(命中)  命中率   本次成本(元)")
    for index, usage in enumerate(usages, start=1):
        print(
            f"  {index:<5} {usage.input_tokens:>12} {usage.cache_read_tokens:>12}"
            f" {usage.cache_hit_rate:>8.1%} {cost_of(usage):>14.8f}"
        )
    actual = cost_of(total)
    baseline = cost_without_cache(total)
    saved = 0.0 if baseline <= 0 else (baseline - actual) / baseline
    print(f"  合计命中率 {total.cache_hit_rate:.1%}")
    print(f"  实际成本 {actual:.8f} 元 / 全部按未命中计 {baseline:.8f} 元 / 节省 {saved:.1%}")
    return actual, baseline


async def main() -> None:
    stable_actual, stable_baseline = report(
        f"场景 A:前缀稳定({CALLS} 次调用,system 逐字节相同)",
        await call_times(FakeCachingEndpoint(), suffix=lambda index: ""),
    )
    volatile_actual, volatile_baseline = report(
        f"场景 B:前缀漂移({CALLS} 次调用,system 尾部带唯一值)",
        await call_times(
            FakeCachingEndpoint(),
            # 反模式:把易变内容放进常量区。真实项目里常见的是时间戳、请求 id、用户名。
            # 这里带上序号,是因为毫秒级时钟在一个循环里可能给出相同的串——
            # 那会伪装成「前缀稳定」,把要演示的反例变成正例。
            suffix=lambda index: f"\n\n本次请求:{datetime.now(UTC).isoformat()}#{index}",
        ),
    )

    stable_saved = 1 - stable_actual / stable_baseline
    volatile_saved = 1 - volatile_actual / volatile_baseline
    print(
        f"\n结论:同样 {CALLS} 次调用、同样的 prompt 内容,"
        f"前缀稳定省 {stable_saved:.1%},前缀漂移省 {volatile_saved:.1%}。\n"
        "省下的钱不是「开了缓存」自动来的,是「前缀逐字节一致」换来的。"
        "框架能做三件事:打点(Anthropic 断点)、读数(Usage 三字段 + cache_hit_rate)、"
        "守住装配纪律(system 恒在头部、tools 顺序不动、易变内容一律放尾部)。\n"
        "把时间戳塞进 system 这类写法,命中率归零且不会报任何错——"
        "所以纪律只能靠约定和用例守,指望不上报错提醒。"
    )


if __name__ == "__main__":
    asyncio.run(main())
