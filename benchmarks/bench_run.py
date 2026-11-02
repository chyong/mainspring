"""T5-5 轻量性能基准:量化框架自身开销,而不是模型快慢。

三个口号要变成数字:「轻量」= 单次 run 的框架开销多少、一次工具步多加多少、一次 run
占多少内存。做法是把模型换成零延迟替身,这样测出来的时间几乎全是框架自己的账;再用
`TimedModel` 把模型调用耗时单独记下来,端到端减去它就是框架开销(含工具执行与事件发射)。

运行:
    python benchmarks/bench_run.py                  # 默认:合成模型 + 回放夹具,零 API 零网络
    python benchmarks/bench_run.py --json           # 同上,输出机器可读结果(CI 归档用)
    python benchmarks/bench_run.py --mode live      # 本机 Ollama 真机一键跑

口径说明:
    - 合成模型单步:模型立即返回终答,端到端 ≈ 组装 + 事件 + 校验 + 落库的固定成本;
    - 工具步:模型先发一次工具调用再收尾,差值 = 工具管道 + 回填的增量;
    - 回放:已提交夹具(support_triage),含白名单 Hook、两次工具、结构化输出解析;
    - 内存:tracemalloc 峰值,只统计 Python 侧分配(不含解释器与依赖的常驻基线)。
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import statistics
import sys
import time
import tracemalloc
from collections.abc import AsyncIterator
from pathlib import Path
from types import ModuleType
from typing import Any

from mainspring import Agent, Runner, tool
from mainspring.model import ChatModel, ModelProfile, ModelSettings, Provider, StreamEvent
from mainspring.testing import ReplayModel
from mainspring.types import (
    Message,
    ModelResponse,
    TextPart,
    ToolCall,
    ToolSpec,
    Usage,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "examples" / "fixtures"

SYNTHETIC_PROFILE = ModelProfile(model="bench-zero", context_window=8192, supports_tools=True)


class NullSink:
    """吞掉事件:基准只测 emit 的调用成本,不把控制台 I/O 算进框架账里。"""

    async def emit(self, event: Any) -> None:
        return None


class TimedModel(ChatModel):
    """包装模型,累计 chat 耗时;run 的端到端减去它就是框架开销。"""

    def __init__(self, inner: ChatModel) -> None:
        super().__init__(profile=inner.profile, provider=inner.provider, settings=inner.settings)
        self.inner = inner
        self.calls = 0
        self.seconds = 0.0

    def reset(self) -> float:
        seconds = self.seconds
        self.calls = 0
        self.seconds = 0.0
        return seconds

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        start = time.perf_counter()
        response = await self.inner.chat(messages, tools, settings)
        self.seconds += time.perf_counter() - start
        self.calls += 1
        return response

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        # 简化口径:复用 chat 的计时与结果,只发 usage / finish 两个事件,不逐片发 text
        # (基准只关心耗时与终态,不消费流式文本)
        aggregator_response = await self.chat(messages, tools, settings)
        yield StreamEvent(type="usage", usage=aggregator_response.usage)
        yield StreamEvent(type="finish", finish_reason=aggregator_response.finish_reason)


class ScriptedModel(ChatModel):
    """按脚本返回响应的零延迟模型:第一次调工具,第二次收尾(stop)。"""

    def __init__(self, *, with_tool_call: bool) -> None:
        super().__init__(profile=SYNTHETIC_PROFILE, provider=Provider(name="bench"))
        self.with_tool_call = with_tool_call
        self.step = 0

    def reset(self) -> None:
        self.step = 0

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        self.step += 1
        if self.with_tool_call and self.step == 1:
            return ModelResponse(
                message=Message(
                    role="assistant",
                    tool_calls=[ToolCall(id="call_bench", name="noop", arguments='{"value":"x"}')],
                ),
                usage=Usage(input_tokens=10, output_tokens=4),
                finish_reason="tool_calls",
            )
        return ModelResponse(
            message=Message(role="assistant", content=[TextPart(text="done")]),
            usage=Usage(input_tokens=10, output_tokens=4),
            finish_reason="stop",
        )

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        response = await self.chat(messages, tools, settings)
        yield StreamEvent(type="text", text=response.message.text_content())
        yield StreamEvent(type="usage", usage=response.usage)
        yield StreamEvent(type="finish", finish_reason=response.finish_reason)


def _stats(samples: list[float], *, scale: float = 1.0) -> dict[str, float]:
    """样本统计(p50 / p95 / mean / min / max),scale 做单位换算(秒 → 毫秒传 1000)。

    p95 取最近邻下标(floor(0.95 * N))而非插值——基准要的是跨版本可复现的口径,
    不是统计学意义的精确分位数。
    """
    sorted_samples = sorted(samples)
    p95_index = min(len(sorted_samples) - 1, int(len(sorted_samples) * 0.95))
    return {
        "p50": statistics.median(sorted_samples) * scale,
        "p95": sorted_samples[p95_index] * scale,
        "mean": statistics.fmean(sorted_samples) * scale,
        "min": sorted_samples[0] * scale,
        "max": sorted_samples[-1] * scale,
    }


@tool
def noop(value: str) -> str:
    """空操作:只为让工具管道走一遍完整流程。"""
    return value


async def _synthetic_runs(*, with_tool_call: bool, iterations: int) -> dict[str, Any]:
    """零延迟模型下的固定成本:端到端 vs 模型耗时(差值即框架开销)。"""
    scripted = ScriptedModel(with_tool_call=with_tool_call)
    timed = TimedModel(scripted)
    agent = Agent(
        name="bench",
        instructions="调用 noop 后回答 ok。",
        model=timed,
        tools=[noop] if with_tool_call else [],
        max_turns=4,
    )
    runner = Runner(sink=NullSink())
    totals: list[float] = []
    model_seconds: list[float] = []
    for _ in range(iterations):
        scripted.reset()
        timed.reset()
        start = time.perf_counter()
        await runner.run(agent, "bench")
        totals.append(time.perf_counter() - start)
        model_seconds.append(timed.seconds)
    overhead = [total - model for total, model in zip(totals, model_seconds, strict=True)]
    return {
        "iterations": iterations,
        "total_ms": _stats(totals, scale=1000.0),
        "model_ms": _stats(model_seconds, scale=1000.0),
        "overhead_ms": _stats(overhead, scale=1000.0),
    }


def _load_example(name: str) -> ModuleType:
    """按路径加载示例模块:基准复用示例的 Agent 声明,避免夹具与 prompt 双份维护。"""
    path = ROOT / "examples" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_bench_{name}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载示例 {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


async def _replay_runs(*, iterations: int) -> dict[str, Any]:
    """回放已提交夹具:白名单 Hook + 两次工具 + 结构化输出解析,零网络。"""
    example = _load_example("support_triage")
    fixture = example.load_fixture(example.FIXTURE)
    runner = Runner(sink=NullSink())
    samples: list[float] = []
    for _ in range(iterations):
        model = ReplayModel(fixture)
        model.profile = example.PROFILE
        agent = example.build_agent(model)
        start = time.perf_counter()
        await runner.run(agent, example.PROMPT)
        samples.append(time.perf_counter() - start)
    return {"iterations": iterations, "total_ms": _stats(samples, scale=1000.0)}


async def _memory() -> dict[str, float]:
    """tracemalloc 峰值:一次合成 run 的 Python 侧分配。"""
    scripted = ScriptedModel(with_tool_call=True)
    agent = Agent(
        name="bench-memory",
        instructions="调用 noop 后回答 ok。",
        model=scripted,
        tools=[noop],
        max_turns=4,
    )
    runner = Runner(sink=NullSink())
    tracemalloc.start()
    await runner.run(agent, "bench")
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {"current_kb": current / 1024, "peak_kb": peak / 1024}


async def _live_runs(*, model: str, iterations: int) -> dict[str, Any]:
    """真机一键:本机 Ollama 跑一个小工具循环,分离模型耗时与框架开销。"""
    from mainspring.providers.ollama import create_model

    profile = ModelProfile(model=model, context_window=8192, supports_tools=True)
    totals: list[float] = []
    model_seconds: list[float] = []
    for _ in range(iterations):
        timed = TimedModel(create_model(model, profile=profile))
        timed.reset()
        agent = Agent(
            name="bench-live",
            instructions="调用 noop 工具,参数 value='ok',然后一句话回答。",
            model=timed,
            tools=[noop],
            max_turns=4,
        )
        runner = Runner(sink=NullSink())
        start = time.perf_counter()
        await runner.run(agent, "请调用 noop。")
        totals.append(time.perf_counter() - start)
        model_seconds.append(timed.seconds)
    overhead = [total - model for total, model in zip(totals, model_seconds, strict=True)]
    return {
        "model": model,
        "iterations": iterations,
        "total_ms": _stats(totals, scale=1000.0),
        "model_ms": _stats(model_seconds, scale=1000.0),
        "overhead_ms": _stats(overhead, scale=1000.0),
    }


def _print_report(result: dict[str, Any]) -> None:
    def line(label: str, stat: dict[str, float], unit: str = "ms") -> None:
        print(
            f"  {label:<14} p50 {stat['p50']:.3f} {unit} · p95 {stat['p95']:.3f} {unit}"
            f" · mean {stat['mean']:.3f} {unit}"
        )

    print("\n== 合成模型 · 单步 run(无 I/O)==")
    print(f"  N={result['single']['iterations']}")
    line("端到端", result["single"]["total_ms"])
    line("其中模型调用", result["single"]["model_ms"])
    line("框架开销", result["single"]["overhead_ms"])

    print("\n== 合成模型 · 工具步(1 次工具调用)==")
    print(f"  N={result['tool_step']['iterations']}")
    line("端到端", result["tool_step"]["total_ms"])
    line("框架开销", result["tool_step"]["overhead_ms"])

    print("\n== 回放 · 客服工单夹具(含 Hook / 工具 / 结构化输出)==")
    print(f"  N={result['replay']['iterations']}")
    line("端到端", result["replay"]["total_ms"])

    if "memory" in result:
        print("\n== 内存 · 单次 run(tracemalloc)==")
        print(f"  峰值 {result['memory']['peak_kb']:.1f} KB")

    if "live" in result:
        print(f"\n== 真机 · Ollama {result['live']['model']}==")
        print(f"  N={result['live']['iterations']}")
        line("端到端", result["live"]["total_ms"])
        line("其中模型调用", result["live"]["model_ms"])
        line("框架开销", result["live"]["overhead_ms"])


async def run(mode: str, *, json_output: bool) -> int:
    """按模式跑基准并输出(replay = 三组合成 + 内存;live = 真机),机器可读结果走 --json。

    前置条件:回放夹具 examples/fixtures/support_triage.json 已提交,缺失返回 2——
    夹具属于仓库资产,不存在说明仓库状态不完整,而不是基准该跳过。
    """
    if not (FIXTURES / "support_triage.json").exists():
        print(f"缺少回放夹具: {FIXTURES / 'support_triage.json'}", file=sys.stderr)
        return 2

    result: dict[str, Any] = {}
    if mode == "live":
        result["live"] = await _live_runs(model="qwen3:14b", iterations=3)
    else:
        result["single"] = await _synthetic_runs(with_tool_call=False, iterations=300)
        result["tool_step"] = await _synthetic_runs(with_tool_call=True, iterations=200)
        result["replay"] = await _replay_runs(iterations=50)
        result["memory"] = await _memory()

    if json_output:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_report(result)
    return 0


def main() -> int:
    """CLI 入口;透传 run() 的退出码(0 正常 / 2 缺夹具)。"""
    parser = argparse.ArgumentParser(description="mainspring 轻量性能基准(T5-5)")
    parser.add_argument(
        "--mode",
        choices=["replay", "live"],
        default="replay",
        help="replay=合成模型 + 已提交夹具(CI 零网络);live=本机 Ollama 真机",
    )
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args()
    return asyncio.run(run(args.mode, json_output=args.json))


if __name__ == "__main__":
    sys.exit(main())
