"""T4-4 真机验收:一次 run 的 span 树真的进了 Jaeger,并回查 run_id + step_id 关联。

用法:
    docker compose up -d jaeger
    uv run --all-extras python scripts/smoke_otel_jaeger.py

为什么要有这个脚本:内存 exporter 只能证明「我以为导出了」;真机才能证明 OTLP HTTP
链路上的 span 树、父子引用、属性名在 Jaeger 里确实可查。验收标准里「Jaeger 里一次 run
完整树;run_id + step_id 关联正确」就是靠这个脚本收口。

断言(任一不满足即非零退出):
    1. /api/services 里有服务 mainspring;
    2. 该 run 的根 span 是 `run demo`,带 mainspring.run_id == 本次 RunResult.run_id;
    3. 所有子 span(run/chat/tool)以 CHILD_OF 指向根 span,且各自带 run_id;
    4. tool span 带 step_id(与事件流里的 step 序号对齐)。
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import urllib.request
from typing import Any

from mainspring.agent import Agent
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring.tool import tool
from mainspring.types import Message, ModelResponse, ToolCall, Usage
from mainspring_otel import otlp_sink

JAEGER_API = "http://127.0.0.1:16686/api"
SERVICE = "mainspring"


@tool
def echo(text: str) -> str:
    """原样返回文本。"""
    return text


def _final(text: str) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text),
        usage=Usage(input_tokens=20, output_tokens=8),
        finish_reason="stop",
    )


def _call() -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            tool_calls=[ToolCall(id="call_echo", name="echo", arguments='{"text": "你好"}')],
        ),
        usage=Usage(input_tokens=10, output_tokens=5),
        finish_reason="tool_calls",
    )


def _get_json(path: str) -> Any:
    with urllib.request.urlopen(f"{JAEGER_API}{path}", timeout=5) as response:
        return json.loads(response.read().decode())


def _tags(span: dict[str, Any]) -> dict[str, Any]:
    return {tag["key"]: tag["value"] for tag in span.get("tags", [])}


def _find_trace(run_id: str, *, timeout: float = 15.0) -> dict[str, Any] | None:
    """Jaeger 批量导出有延迟,轮询等 trace 落库。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        payload = _get_json(f"/traces?service={SERVICE}&limit=50")
        for trace in payload.get("data", []):
            for span in trace.get("spans", []):
                if _tags(span).get("mainspring.run_id") == run_id:
                    return trace
        time.sleep(1.0)
    return None


def _find_root(trace: dict[str, Any], run_id: str) -> dict[str, Any] | None:
    """根 span = 无 CHILD_OF 引用且 run_id 匹配的那个(子 span 也带 run_id 属性)。"""
    for span in trace["spans"]:
        if not span.get("references") and _tags(span).get("mainspring.run_id") == run_id:
            return span
    return None


def _check(trace: dict[str, Any], run_id: str) -> tuple[list[str], dict[str, Any] | None]:
    """按模块 docstring 的断言逐条核对 trace 结构,返回(问题清单, 根 span)。

    根 span 交给调用方打印树;问题全部收集完才返回而不是发现一处就停——
    一次跑完暴露所有缺口,免得修一个冒一个。
    """
    spans = trace["spans"]
    problems: list[str] = []
    root = _find_root(trace, run_id)
    if root is None:
        return [f"trace 里找不到无引用的 run_id={run_id} 根 span"], None
    if root["operationName"] != "run demo":
        problems.append(f"根 span 名应为 'run demo',实际 {root['operationName']!r}")

    children = [span for span in spans if span["spanID"] != root["spanID"]]
    for child in children:
        parents = [ref["spanID"] for ref in child.get("references", [])]
        if root["spanID"] not in parents:
            problems.append(f"{child['operationName']} 未指向根 span")
        if _tags(child).get("mainspring.run_id") != run_id:
            problems.append(f"{child['operationName']} 缺 run_id 属性")

    tool_spans = [span for span in children if span["operationName"] == "tool echo"]
    if not tool_spans:
        problems.append("缺 tool echo span")
    elif "mainspring.step_id" not in _tags(tool_spans[0]):
        problems.append("tool span 缺 step_id 属性")
    return problems, root


def _print_tree(root: dict[str, Any], children: list[dict[str, Any]]) -> None:
    print(f"trace {root.get('traceID', '')[:16]}…")
    print(f"  run demo  {_tags(root).get('mainspring.run_id')}")
    for child in sorted(children, key=lambda span: span["startTime"]):
        step = _tags(child).get("mainspring.step_id", "?")
        print(f"    ├─ {child['operationName']}  step={step}")


async def main() -> int:
    """入口:TestModel 跑一次 run 导出 OTLP → 轮询 Jaeger 查询 API → 断言逐项收口。

    前置条件:Jaeger 已起(见模块 docstring 的 docker compose 命令),查询端口 16686 可达。
    退出码:0 验收通过;1 未查到 trace 或断言有问题。
    """
    sink = otlp_sink()
    model = TestModel([_call(), _final("完成")])
    agent = Agent(name="demo", instructions="", model=model, tools=[echo])
    result = await Runner(sink=sink).run(agent, "开始")
    await sink.aclose()  # force_flush + shutdown:批量处理器此时才真正发出去

    trace = _find_trace(result.run_id)
    if trace is None:
        print(f"15s 内 Jaeger 未收到 run_id={result.run_id} 的 trace")
        return 1

    problems, root = _check(trace, result.run_id)
    if root is not None:
        children = [span for span in trace["spans"] if span["spanID"] != root["spanID"]]
        _print_tree(root, children)

    services = _get_json("/services").get("data", [])
    if SERVICE not in services:
        problems.append(f"Jaeger 服务列表缺 {SERVICE!r}(已有: {services})")

    if problems:
        print("\n验收失败:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print(f"\n验收通过:run_id={result.run_id} · {len(trace['spans'])} 个 span 完整建树")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
