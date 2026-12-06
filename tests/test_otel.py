"""T4-4:OTel span 树 / 成本汇总 / 事件流回放。

观测面的三条承诺,各一组用例:

① **span 树可导航**:一次 run 的 run / llm / tool span 以 run_id + step_id 关联成树,
   workflow 子 run 借 parent_run_id 挂到合成 root 下(T4-2 遗留复选框);
② **脱敏默认开启**:payload 里疑似密钥的字段出门即掩码,显式 redact=False 才放行——
   观测设施本身不能成为泄密通道;
③ **成本如实记账**:价格表四列(输入 / 输出 / 缓存读 / 缓存写)分栏计价,未知模型
   不猜价、单独记入 unpriced;回放输出与原始 ConsoleSink 记录逐行一致。
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
from mainspring.agent import Agent
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring.tool import tool
from mainspring.tracing import ConsoleSink
from mainspring.types import (
    Message,
    ModelResponse,
    RunEvent,
    ToolCall,
    Usage,
)

# 可选外挂缺失即整文件跳过(otel 用例同时要 workflow 建子 run):不再手写 --ignore 名单
pytest.importorskip("mainspring_otel", reason="缺 mainspring-otel 外挂")
pytest.importorskip("mainspring_workflow", reason="缺 mainspring-workflow 外挂")
from mainspring_otel import (
    CostTracker,
    PriceTable,
    filter_events,
    in_memory_sink,
    load_events,
    parse_events,
    replay_to,
)
from mainspring_otel.replay import main
from mainspring_workflow import Workflow


def _final(text: str, usage: Usage | None = None) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text),
        usage=usage or Usage(),
        finish_reason="stop",
    )


def _call(name: str, arguments: dict[str, Any]) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            tool_calls=[ToolCall(id=f"call_{name}", name=name, arguments=json.dumps(arguments))],
        ),
        usage=Usage(input_tokens=10, output_tokens=5),
        finish_reason="tool_calls",
    )


@tool
def echo(text: str) -> str:
    """原样返回文本。"""
    return text


def _span(spans: list[Any], name: str) -> Any:
    return next(span for span in spans if span.name == name)


async def test_run_llm_tool_spans_form_a_tree() -> None:
    """父子关系与归属属性逐项验:llm / tool 都挂在 run root 下,用量在 root 汇总。"""
    sink, exporter = in_memory_sink()
    model = TestModel(
        [_call("echo", {"text": "你好"}), _final("完成", Usage(input_tokens=20, output_tokens=8))]
    )
    agent = Agent(name="demo", instructions="", model=model, tools=[echo])

    result = await Runner(sink=sink).run(agent, "开始")
    await sink.aclose()

    spans = exporter.get_finished_spans()
    root = _span(spans, "run demo")
    assert root.attributes["mainspring.run_id"] == result.run_id
    assert root.attributes["mainspring.finish_reason"] == "stop"
    assert root.attributes["gen_ai.usage.input_tokens"] == 30  # 两次模型调用累计

    assert root.context is not None
    llm_spans = [span for span in spans if span.name == "chat test-model"]
    assert len(llm_spans) == 2
    tool_span = _span(spans, "tool echo")
    for child in [*llm_spans, tool_span]:
        assert child.parent is not None and child.parent.span_id == root.context.span_id
        assert child.attributes["mainspring.run_id"] == result.run_id
    assert tool_span.attributes["mainspring.step_id"] == 1
    assert tool_span.attributes["mainspring.tool.is_error"] is False
    assert llm_spans[0].attributes["mainspring.llm.attempts"] == 1


async def test_redaction_is_on_by_default() -> None:
    """默认脱敏:hook payload 里的 api_key 出门即掩码,密钥不许进观测后端。"""
    sink, exporter = in_memory_sink()
    await sink.emit(
        RunEvent(run_id="run-1", step_id=0, seq=0, type="run_started", payload={}, ts=100.0)
    )
    await sink.emit(
        RunEvent(
            run_id="run-1",
            step_id=0,
            seq=1,
            type="hook",
            payload={
                "hook_name": "permission",
                "verdict": "allow",
                "reason": "ok",
                "api_key": "sk-secret",
            },
            ts=101.0,
        )
    )
    await sink.aclose()

    hook_span = _span(exporter.get_finished_spans(), "hook permission")
    assert hook_span.attributes["mainspring.hook.api_key"] == "***"
    assert "sk-secret" not in json.dumps({k: str(v) for k, v in hook_span.attributes.items()})


async def test_redaction_can_be_disabled_explicitly() -> None:
    """opt-in 才放行:关闭脱敏必须是显式决定,不能是默认行为。"""
    sink, exporter = in_memory_sink(redact=False)
    await sink.emit(RunEvent(run_id="r", step_id=0, seq=0, type="run_started", payload={}, ts=1.0))
    await sink.emit(
        RunEvent(
            run_id="r",
            step_id=0,
            seq=1,
            type="hook",
            payload={"hook_name": "h", "api_key": "sk-secret"},
            ts=2.0,
        )
    )
    await sink.aclose()

    assert _span(exporter.get_finished_spans(), "hook h").attributes["mainspring.hook.api_key"] == (
        "sk-secret"
    )


async def test_workflow_child_run_is_parented_under_root() -> None:
    """workflow 无自身模型调用:root 是合成 span,子 run 挂其下仍成单棵树。"""
    sink, exporter = in_memory_sink()
    worker = Agent(name="worker", instructions="", model=TestModel([_final("完成")]))
    workflow = Workflow(runner=Runner(sink=sink))
    workflow.add_agent(worker)
    workflow.set_entry("worker")

    result = await workflow.run("干活")
    await sink.aclose()

    spans = exporter.get_finished_spans()
    root = _span(spans, f"run {result.run_id}")
    assert root.attributes["mainspring.synthetic"] is True
    child_id = result.agent_run_ids[0]
    child = _span(spans, "run worker")
    assert child.attributes["mainspring.run_id"] == child_id
    assert child.parent is not None and child.parent.span_id == root.context.span_id


def test_price_table_and_cost_summary(tmp_path: Path) -> None:
    """四列分栏计价按百万 token 折算;表外模型返回 None——不猜价是底线。"""
    path = tmp_path / "prices.csv"
    path.write_text(
        "model,input_per_1m,output_per_1m,cache_read_per_1m,cache_write_per_1m\ngpt-x,1,2,0.5,3\n",
        encoding="utf-8",
    )
    prices = PriceTable.from_csv(path)

    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=500_000,
        cache_read_tokens=2_000_000,
        cache_creation_tokens=100_000,
    )
    assert prices.cost("gpt-x", usage) == pytest.approx(1 + 1 + 1 + 0.3)
    assert prices.cost("mystery", usage) is None


async def test_cost_tracker_aggregates_per_run_and_model(tmp_path: Path) -> None:
    """跨步聚合到模型粒度;unpriced 调用单独记账,不许静默并进总额。"""
    path = tmp_path / "prices.csv"
    path.write_text(
        "model,input_per_1m,output_per_1m,cache_read_per_1m,cache_write_per_1m\ngpt-x,1,2,0.5,3\n",
        encoding="utf-8",
    )
    prices = PriceTable.from_csv(path)
    tracker = CostTracker(prices)

    await tracker.emit(
        RunEvent(
            run_id="r1",
            step_id=1,
            seq=0,
            type="llm_call",
            payload={
                "model": "gpt-x",
                "usage": Usage(input_tokens=100, output_tokens=50).model_dump(),
            },
            ts=1.0,
        )
    )
    await tracker.emit(
        RunEvent(
            run_id="r1",
            step_id=2,
            seq=0,
            type="llm_call",
            payload={
                "model": "gpt-x",
                "usage": Usage(input_tokens=200, output_tokens=100).model_dump(),
            },
            ts=2.0,
        )
    )
    await tracker.emit(
        RunEvent(
            run_id="r1",
            step_id=3,
            seq=0,
            type="llm_call",
            payload={"model": "mystery", "usage": Usage(input_tokens=10).model_dump()},
            ts=3.0,
        )
    )

    summary = tracker.summary()
    priced = next(entry for entry in summary.entries if entry.model == "gpt-x")
    assert priced.usage.input_tokens == 300 and priced.usage.output_tokens == 150
    assert priced.cost_usd == pytest.approx(0.0006)  # (300*1 + 150*2) / 1e6
    assert summary.total_usd == pytest.approx(0.0006)
    assert summary.unpriced == (("r1", "mystery"),)


async def test_otel_sink_attaches_cost_to_spans(tmp_path: Path) -> None:
    """成本落到 span 属性:llm 与 run root 各记各的,trace 里直接可读,不用二次汇总。"""
    path = tmp_path / "prices.csv"
    path.write_text(
        "model,input_per_1m,output_per_1m,cache_read_per_1m,cache_write_per_1m\n"
        "test-model,1,2,0,0\n",
        encoding="utf-8",
    )
    sink, exporter = in_memory_sink(prices=PriceTable.from_csv(path))
    model = TestModel([_final("完成", Usage(input_tokens=1000, output_tokens=500))])
    agent = Agent(name="demo", instructions="", model=model)

    await Runner(sink=sink).run(agent, "开始")
    await sink.aclose()

    spans = exporter.get_finished_spans()
    llm_span = _span(spans, "chat test-model")
    assert llm_span.attributes["mainspring.cost_usd"] == pytest.approx(0.002)
    root = _span(spans, "run demo")
    assert root.attributes["mainspring.cost_usd"] == pytest.approx(0.002)


async def test_replay_reproduces_console_sink_output(tmp_path: Path) -> None:
    """回放保真:按 run_id 过滤后逐行一致;include_children=True 时子 run 事件不丢。"""
    original = io.StringIO()
    sink = ConsoleSink(stream=original)
    events = [
        RunEvent(run_id="root", step_id=0, seq=0, type="run_started", payload={"agent_name": "a"}),
        RunEvent(
            run_id="child",
            parent_run_id="root",
            step_id=0,
            seq=0,
            type="run_started",
            payload={"agent_name": "b"},
        ),
        RunEvent(run_id="root", step_id=1, seq=0, type="llm_call", payload={"model": "m"}),
        RunEvent(run_id="root", step_id=1, seq=1, type="run_finished", payload={}),
    ]
    for event in events:
        await sink.emit(event)

    path = tmp_path / "events.jsonl"
    path.write_text(original.getvalue(), encoding="utf-8")
    loaded = load_events(path)
    replayed = io.StringIO()
    count = await replay_to(filter_events(loaded, run_id="root"), ConsoleSink(stream=replayed))

    assert count == 3
    expected = [line for line in original.getvalue().splitlines() if '"child"' not in line]
    assert replayed.getvalue().splitlines() == expected
    assert filter_events(loaded, run_id="root", include_children=True) == loaded


def test_replay_cli_filters_by_run_id(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """CLI 过滤:只回放指定 run,命中数与 stderr 摘要口径一致。"""
    path = tmp_path / "events.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "run_id": "a",
                        "parent_run_id": None,
                        "step_id": 0,
                        "seq": 0,
                        "type": "run_started",
                        "payload": {"agent_name": "a"},
                        "ts": 1.0,
                    }
                ),
                json.dumps(
                    {
                        "run_id": "b",
                        "parent_run_id": None,
                        "step_id": 0,
                        "seq": 0,
                        "type": "run_started",
                        "payload": {"agent_name": "b"},
                        "ts": 1.0,
                    }
                ),
            ]
        ),
        encoding="utf-8",
    )

    assert main([str(path), "--run-id", "b"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out.strip())["run_id"] == "b"
    assert "已回放 1 条事件" in captured.err


def test_parse_events_reports_line_number() -> None:
    """坏行报行号:jsonl 逐行解析,错在第几行要说清楚,排查才不用二分。"""
    good = '{"run_id": "a", "step_id": 0, "seq": 0, "type": "run_started", "payload": {}}'
    with pytest.raises(ValueError, match="第 2 行"):
        parse_events([good, "{"], source="x.jsonl")


def test_price_table_rejects_missing_columns(tmp_path: Path) -> None:
    """缺必需列在加载期拒绝:价格表坏了宁可启动失败,不许运行期算错账。"""
    path = tmp_path / "bad.csv"
    path.write_text("model,input_per_1m\nx,1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="必需列"):
        PriceTable.from_csv(path)
