"""长会话压缩演示(T3-11 / T3-7):20 轮不爆窗,零 API。

同一个 agent、同一串工具调用,跑两遍:

    A 不压缩(agent.context_policy=None)→ 请求视图线性增长,第 N 轮的请求带着前 N-1 轮
       的全部工具结果,迟早撞窗口;
    B 压缩(compact_threshold=0.8 / keep_recent_turns=2)→ 超过预算后开始截断与摘要,
       请求视图停在窗口预算附近,轮数继续增加也不再涨。

数字怎么来的:`TestModel` 记录每次调用的实际消息(它就是发出去的那份),用
`TokenCounter` 估算 token——量的是「请求视图」而不是「会话原文」,因为会爆窗的是前者。
会话原文一字不改(压缩只作用于请求视图),所以 A/B 的会话长度相同、请求长度不同。

跑法:

    uv run python examples/long_session.py
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

from mainspring.agent import Agent
from mainspring.context import ContextPolicy
from mainspring.model import ModelProfile, ModelSettings, TestModel
from mainspring.runner import Runner
from mainspring.tokens import default_counter
from mainspring.tool import Tool, tool
from mainspring.types import Message, ModelResponse, RunConfig, RunEvent, ToolCall, Usage

ROUNDS = 20
WINDOW = 1200  # 故意给小窗口:真机动辄 128k,不把窗口缩小就演示不出爆窗
COUNTER = default_counter()


@tool
def read_section(index: int) -> str:
    """读取手册第 index 节,返回该节正文。"""
    return (
        f"第 {index} 节:这部分讲的是配置项的来龙去脉,"
        + "细节很多但其中只有一两句是决策依据。" * 12
        + f"(第 {index} 节结束)"
    )


TOOLS: list[Tool] = [read_section]


def _tool_script(rounds: int) -> list[ModelResponse | str]:
    """造 rounds 轮脚本:每轮一次 read_section 调用,最后收尾。"""
    script: list[ModelResponse | str] = []
    for index in range(rounds):
        script.append(
            ModelResponse(
                message=Message(
                    role="assistant",
                    content="",
                    tool_calls=[
                        ToolCall(
                            id=f"c{index}",
                            name="read_section",
                            arguments=json.dumps({"index": index}),
                        )
                    ],
                ),
                usage=Usage(input_tokens=20, output_tokens=8),
                finish_reason="tool_calls",
            )
        )
    script.append("读完 20 节,结论是没结论。")
    return script


class _Sink:
    """收集事件:压缩次数与每次压缩前后 token 是这条演示的核心数字。"""

    def __init__(self) -> None:
        self.compactions: list[tuple[int, dict[str, object]]] = []  # (step_id, payload)

    async def emit(self, event: RunEvent) -> None:
        if event.type == "context_compact":
            self.compactions.append((event.step_id, dict(event.payload)))

    def steps(self) -> set[int]:
        return {step for step, _ in self.compactions}


@dataclass
class Run:
    label: str
    request_tokens: list[int]
    request_messages: list[int]
    compactions: list[tuple[int, dict[str, object]]]

    @property
    def peak(self) -> int:
        return max(self.request_tokens)

    def compacted_steps(self) -> set[int]:
        """第几次模型调用触发了压缩(step_id 与请求序号对齐,便于在表里定位)。"""
        return {step for step, _ in self.compactions}


def _prompt_tokens(model: TestModel) -> tuple[list[int], list[int]]:
    """逐次调用估算请求视图的 token 与消息条数(量的是真发出去的那份)。"""
    tokens: list[int] = []
    counts: list[int] = []
    for call in model.calls:
        tokens.append(COUNTER.count_messages(call.messages))
        counts.append(len(call.messages))
    return tokens, counts


async def _run(label: str, policy: ContextPolicy | None) -> Run:
    model = TestModel(
        _tool_script(ROUNDS),
        profile=ModelProfile(model=f"scripted-{label}", context_window=WINDOW, supports_tools=True),
    )
    agent = Agent(
        name="manual-reader",
        instructions="你按节读手册,每节读完再读下一节。",
        model=model,
        model_settings=ModelSettings(temperature=0.0),
        tools=TOOLS,
        context_policy=policy,
    )
    sink = _Sink()
    # no_progress_steps 放宽:本演示故意连续 20 次调同一个工具,而默认 5 步相同工具序列即
    # 判定「无进展」并优雅收尾(T2-4)——那是另一个正确行为,这里不希望它打断演示。
    result = await Runner(sink=sink).run(
        agent, "把手册读一遍", cfg=RunConfig(no_progress_steps=ROUNDS + 5)
    )
    assert result.status == "finished", result.status
    tokens, counts = _prompt_tokens(model)
    return Run(
        label=label, request_tokens=tokens, request_messages=counts, compactions=sink.compactions
    )


def _table(left: Run, right: Run) -> list[str]:
    lines = [
        "| 第几次调用 | A 请求 token | A 消息数 | B 请求 token | B 消息数 | B 这一步压缩了吗 |",
        "|---|---|---|---|---|---|",
    ]
    compacted = right.compacted_steps()
    for index in range(max(len(left.request_tokens), len(right.request_tokens))):
        a_tokens = left.request_tokens[index] if index < len(left.request_tokens) else "-"
        a_msgs = left.request_messages[index] if index < len(left.request_messages) else "-"
        b_tokens = right.request_tokens[index] if index < len(right.request_tokens) else "-"
        b_msgs = right.request_messages[index] if index < len(right.request_messages) else "-"
        # 请求序号 0 对应 step_id 1(emit 在 start_step 之后)
        action = "压缩" if (index + 1) in compacted else ""
        lines.append(f"| {index + 1} | {a_tokens} | {a_msgs} | {b_tokens} | {b_msgs} | {action} |")
    return lines


async def main() -> int:
    plain = await _run("A", None)
    # B 用的两个参数就是框架默认值:演示的不是精调,而是「开 / 关压缩」本身的差别
    compact = await _run("B", ContextPolicy(compact_threshold=0.8, keep_recent_turns=2))

    print(f"窗口预算 {WINDOW} token;各跑 {ROUNDS} 轮,每轮读一节(约 600 字工具结果)")
    print(f"token 口径:{type(COUNTER).__name__}(估算值,真实值还含 chat template 开销)\n")
    for line in _table(plain, compact):
        print(line)

    blown = [index + 1 for index, tokens in enumerate(plain.request_tokens) if tokens > WINDOW]
    print("\n结论:")
    print(
        f"- A 不压缩:请求 token 从 {plain.request_tokens[0]} 涨到 {plain.peak}"
        f"(第 {blown[0] if blown else '-'} 次调用就顶破了 {WINDOW} 的窗口预算),"
        f"末轮是首轮的 {plain.peak / plain.request_tokens[0]:.1f} 倍;"
    )
    print("  真机上这就是 context_length_exceeded,而且**前面几轮就已经在超**——撞窗不是突然发生的;")
    print(
        f"- B 压缩:峰值 {compact.peak} token,共触发 {len(compact.compactions)} 次压缩,"
        f"末 5 轮稳定在 {compact.request_tokens[-1]} token"
        f"(窗口占用 {compact.request_tokens[-1] / WINDOW:.0%})——"
        f"轮数继续加,请求不再涨;"
    )
    for _, payload in compact.compactions[:3]:
        print(
            f"  · 压缩 {payload['before_tokens']} → {payload['after_tokens']} token,"
            f"摘要 {payload['summarized_messages']} 条 /"
            f"截断工具结果 {payload['truncated_tool_results']} 个"
        )
    print("- 两条的会话原文长度一样:压缩只改「请求视图」,Session 里的原文一字不动,")
    print("  所以崩溃恢复 / 换模型重跑永远从原文重算,不会被一份早期摘要锁死。")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
