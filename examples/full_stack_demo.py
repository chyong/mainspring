"""T4-6 M3 验收整合:全外挂联合演示(MCP 工具 + workflow 编排 + OTel 回放)。

运行:
    docker compose up -d jaeger
    uv run --all-extras python examples/full_stack_demo.py
    uv run --all-extras python examples/full_stack_demo.py --no-jaeger   # 只跑本地回放

流程(一条事件总线串起三个外挂):

    1. MCP:起仓库自带的假 stdio server(tests/scripts/fake_mcp_server.py,零外部依赖),
       把 add / echo 注册进 core 的 ToolRegistry——工具来自外部进程,core 本身对 MCP 无感;
    2. workflow:两步编排。analyst 调 MCP 的 add 工具算出 17+25,writer 把结论写成一句话;
       子 agent 不另建 runtime,父 run 由 workflow 注入 parent_run_id;
    3. 观测:一份事件流三处消费——ConsoleSink 落 JSONL(可回放)、OTelSink 进 Jaeger(span 树)、
       CostTracker 按 (run_id, model) 算钱;
    4. 回放:按 workflow 根 run_id(含子 run)过滤 JSONL 交给 ConsoleSink 重放,断言与原始
       记录逐行一致;
    5. Jaeger:回查 HTTP API,打印整次运行的 span 树(根是 workflow 的合成占位 span)。

为什么这样组合:三件事共享同一条事件总线,而不是三套并行系统——MCP 证明「工具从外部进程
进来」,workflow 证明「多 agent 编排复用 core」,OTel + 回放证明「事件流是唯一事实源」。
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

from mainspring.agent import Agent
from mainspring.model import ModelProfile, TestModel
from mainspring.runner import Runner
from mainspring.tool import ToolRegistry
from mainspring.tracing import ConsoleSink
from mainspring.types import Message, ModelResponse, ToolCall, Usage
from mainspring_mcp import register_mcp_tools, stdio_client
from mainspring_otel import (
    DEFAULT_OTLP_ENDPOINT,
    CostTracker,
    FanoutSink,
    PriceTable,
    filter_events,
    load_events,
    otlp_sink,
    replay_to,
)
from mainspring_workflow import Workflow

ROOT = Path(__file__).resolve().parents[1]
MCP_SERVER = ROOT / "tests" / "scripts" / "fake_mcp_server.py"
JAEGER_API = "http://127.0.0.1:16686/api"
SERVICE = "mainspring"
MODEL = "gpt-4o-mini"  # 价格表里收录的模型,demo 里成本能算出来

PROFILE = ModelProfile(
    model=MODEL,
    context_window=128_000,
    supports_tools=True,
    supports_parallel_tool_calls=True,
)


# 下面两个 helper 造 TestModel 的脚本化响应,按传入顺序逐条回放:demo 不出网、
# 结果确定——要验证的是 MCP 注册 / workflow 编排 / 事件回放 / span 树这些联动,
# 不是模型质量
def _tool_call(name: str, arguments: dict[str, Any]) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            tool_calls=[ToolCall(id=f"call_{name}", name=name, arguments=json.dumps(arguments))],
        ),
        usage=Usage(input_tokens=120, output_tokens=40),
        finish_reason="tool_calls",
    )


def _final(text: str) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text),
        usage=Usage(input_tokens=80, output_tokens=30),
        finish_reason="stop",
    )


def _get_json(path: str) -> Any:
    with urllib.request.urlopen(f"{JAEGER_API}{path}", timeout=5) as response:
        return json.loads(response.read().decode())


def _tags(span: dict[str, Any]) -> dict[str, Any]:
    return {tag["key"]: tag["value"] for tag in span.get("tags", [])}


def _fetch_trace(run_id: str, *, timeout: float = 15.0) -> dict[str, Any] | None:
    """Jaeger 批量导出有延迟,轮询等整棵树落库。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        payload = _get_json(f"/traces?service={SERVICE}&limit=50")
        for trace in payload.get("data", []):
            for span in trace.get("spans", []):
                if _tags(span).get("mainspring.run_id") == run_id:
                    return trace
        time.sleep(1.0)
    return None


def _print_tree(trace: dict[str, Any], root_id: str) -> None:
    spans = {span["spanID"]: span for span in trace["spans"]}
    children: dict[str, list[dict[str, Any]]] = {}
    for span in trace["spans"]:
        for reference in span.get("references", []):
            children.setdefault(reference["spanID"], []).append(span)

    def walk(span: dict[str, Any], depth: int) -> None:
        tags = _tags(span)
        suffix = (
            f"synthetic={tags['mainspring.synthetic']}" if tags.get("mainspring.synthetic") else ""
        )
        step = f" step={tags['mainspring.step_id']}" if "mainspring.step_id" in tags else ""
        print(f"{'  ' * depth}├─ {span['operationName']}{step} {suffix}".rstrip())
        for child in sorted(children.get(span["spanID"], []), key=lambda item: item["startTime"]):
            walk(child, depth + 1)

    walk(spans[root_id], 0)


async def _replay(events_path: Path, root_run_id: str) -> int:
    """按根 run(含子 run)过滤后重放,断言与原始 JSONL 逐行一致。"""
    lines = [line for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    selected = filter_events(load_events(events_path), run_id=root_run_id, include_children=True)
    selected_ids = {event.run_id for event in selected}
    expected = [line for line in lines if json.loads(line)["run_id"] in selected_ids]

    buffer = io.StringIO()
    count = await replay_to(selected, ConsoleSink(stream=buffer))
    if count != len(expected) or buffer.getvalue().splitlines() != expected:
        print("回放与原始记录不一致", file=sys.stderr)
        return 1
    print(f"回放 {count} 条事件(根 run {root_run_id},含子 run)→ 与原始 JSONL 逐行一致")
    return 0


async def main() -> int:
    parser = argparse.ArgumentParser(description="M3 全外挂联合演示(T4-6)")
    parser.add_argument(
        "--events",
        default=str(Path(tempfile.gettempdir()) / "mainspring_full_stack_events.jsonl"),
        help="事件流 JSONL 落盘路径(回放用)",
    )
    parser.add_argument("--no-jaeger", action="store_true", help="跳过 OTLP 导出与 Jaeger 回查")
    parser.add_argument("--jaeger-endpoint", default=None, help=f"默认 {DEFAULT_OTLP_ENDPOINT}")
    args = parser.parse_args()
    events_path = Path(args.events)

    client = stdio_client([sys.executable, str(MCP_SERVER)], name="demo-mcp")
    await client.connect()
    try:
        registry = ToolRegistry()
        mcp_tools = await register_mcp_tools(registry, client, prefix="mcp")
        print(f"MCP 注册工具: {[tool.spec.name for tool in mcp_tools]}")

        events_buffer = io.StringIO()
        # FanoutSink 把同一条事件流广播给所有消费方:ConsoleSink 落 JSONL(回放用)、
        # CostTracker 按 (run_id, model) 记账、OTelSink(可选)进 Jaeger——互不感知
        sinks: list[Any] = [ConsoleSink(stream=events_buffer), CostTracker(PriceTable.from_csv())]
        otel = None
        if not args.no_jaeger:
            otel = otlp_sink(args.jaeger_endpoint)
            sinks.append(otel)
        sink = FanoutSink(sinks)
        runner = Runner(sink=sink)

        analyst = Agent(
            name="analyst",
            instructions="你会用 MCP 的 add 工具做加法,不要自己算。",
            model=TestModel(
                [_tool_call("mcp__add", {"a": 17, "b": 25}), _final("17 + 25 = 42")],
                profile=PROFILE,
            ),
            tools=[mcp_tool for mcp_tool in mcp_tools if mcp_tool.spec.name == "mcp__add"],
        )
        writer = Agent(
            name="writer",
            instructions="把分析结论写成一句中文简报。",
            model=TestModel([_final("简报:17 加 25 等于 42。")], profile=PROFILE),
        )
        workflow = Workflow(runner=runner)
        workflow.add_agent(analyst, output_key="analysis")
        # 两步间的数据传递走 workflow 状态:output_key 存、input_fn 取;各步会话独立,
        # writer 看不到 analyst 的工具循环,只拿到一句话结论
        workflow.add_agent(writer, input_fn=lambda state: str(state["analysis"]))

        result = await workflow.run("请算出 17 + 25,并写成一句简报")
        if otel is not None:
            await otel.aclose()  # force_flush:批量处理器这时才真正发出去

        print(f"工作流输出: {result.output}")
        print(f"子 run: {len(result.agent_run_ids)} 个 · 归集用量: {result.usage.model_dump()}")
        summary = sinks[1].summary()
        print(f"成本汇总: ${summary.total_usd:.6f}(未收录模型: {summary.unpriced or '无'})")

        events_path.write_text(events_buffer.getvalue(), encoding="utf-8")
        print(f"事件流已落盘: {events_path}")
        if await _replay(events_path, result.run_id) != 0:
            return 1
    finally:
        await client.aclose()

    if args.no_jaeger:
        print("已跳过 Jaeger(--no-jaeger)")
        return 0

    trace = _fetch_trace(result.run_id)
    if trace is None:
        print(f"Jaeger 未收到根 run {result.run_id} 的 trace")
        return 1
    # 根 span = 没有 references 且带本次 run_id 的那个(workflow 的合成占位 span),
    # 子 run 的 span 都挂在它下面
    root = next(
        span
        for span in trace["spans"]
        if not span.get("references") and _tags(span).get("mainspring.run_id") == result.run_id
    )
    child_runs = {_tags(span).get("mainspring.run_id") for span in trace["spans"]}
    missing = set(result.agent_run_ids) - child_runs
    if missing:
        print(f"Jaeger 树里缺子 run: {sorted(missing)}")
        return 1
    print(f"\nJaeger span 树({len(trace['spans'])} 个 span):")
    _print_tree(trace, root["spanID"])
    print("\nM3 联合验收通过:MCP 工具 → workflow 编排 → OTel span 树 → 事件回放")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
