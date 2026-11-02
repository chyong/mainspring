"""OTel span 导出:RunEvent → run / llm / tool / guardrail span 树(T4-4)。

映射规则(§2.4 事件面):

    run_started           根 span("run <agent>")创建;parent_run_id 指向的父 run 先建占位 span
    llm_call              "chat <model>" 子 span(usage / attempts / finish_reason 全落属性)
    tool_call             "tool <name>" 子 span(is_error 映射 span status=ERROR)
    guardrail             "guardrail <name>" 子 span(verdict / phase / reason)
    hook / fallback       子 span,审计可读
    context_compact 等     作为 run span 的 event 挂载
    run_finished          根 span 收尾:终态 + 总用量(+ 可选成本)
    run_failed            span status=ERROR,异常类型 / 脱敏消息落属性

关键设计:

- **显式父子而非隐式当前 span**:事件流是顺序的,但 Runner 不会把 span 压栈;每个子 span 用
  `set_span_in_context(parent)` 显式指定父上下文,并发 run 互不串线;
- **parent_run_id 建树**:子 agent run 的首个事件带 parent_run_id,若父 run 尚未显式开始
  (workflow 根 run 是虚拟的),先建一个 `synthetic` 占位根 span,Jaeger 里整棵调用树仍然完整;
- **redaction 默认开启**:发 span 前统一走 core `redact_payload`,密钥 / SecretStr 不进属性;
- **时间轴用事件 ts**:llm / tool 事件在完成后才发,span 为瞬时点(ts 起止),根 span 覆盖整段 run;
- 导出器与 SDK 装配留在工厂:`otlp_sink` 走 OTLP HTTP(compose 的 Jaeger 4318),
  测试用 `in_memory_sink` 拿 InMemorySpanExporter 断言 span 树。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

from mainspring.tracing import redact_payload
from mainspring.types import RunEvent, Usage
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Span, Status, StatusCode, Tracer

__all__ = ["DEFAULT_OTLP_ENDPOINT", "OTelSink", "in_memory_sink", "otlp_sink"]

DEFAULT_OTLP_ENDPOINT = "http://127.0.0.1:4318/v1/traces"


@dataclass
class _RunSpan:
    """run_id → 根 span 的登记项;synthetic=True 表示这是给未显式开始的父 run 补的占位。"""

    span: Span
    synthetic: bool = False


@dataclass
class OTelSink:
    """TracingSink 的 OTel 实现:同一实例可服务多次 run / 审批恢复后的续跑。

    假设事件按发射顺序到达(core 事件面保证);即便首个到达的不是 run_started,
    `_ensure_run` 也会补建根 span,树不会断。prices 给了就把成本顺手落 span 属性
    (计费口径见 pricing.py);redact=True 时 payload 先过 core `redact_payload` 再上属性。
    """

    tracer: Tracer
    redact: bool = True
    prices: Any = None  # PriceTable | None:给了就顺手把成本落 span 属性
    provider: TracerProvider | None = field(default=None, repr=False)
    _runs: dict[str, _RunSpan] = field(default_factory=dict, init=False, repr=False)
    _models: dict[str, str] = field(default_factory=dict, init=False, repr=False)

    async def emit(self, event: RunEvent) -> None:
        """事件分发入口:payload 先脱敏(可选),再按事件类型路由到对应 span 构造器。"""
        payload = redact_payload(event.payload) if self.redact else event.payload
        if event.type == "run_started":
            self._start_run(event, payload)
        elif event.type == "run_finished":
            self._finish_run(event, payload)
        elif event.type == "run_failed":
            self._fail_run(event, payload)
        elif event.type == "llm_call":
            self._llm_span(event, payload)
        elif event.type == "tool_call":
            self._tool_span(event, payload)
        elif event.type == "guardrail":
            self._guardrail_span(event, payload)
        elif event.type == "hook":
            self._named_span(event, "hook", payload, "hook_name")
        elif event.type == "model_fallback":
            self._fallback_span(event, payload)
        else:
            self._add_event(self._ensure_run(event), event, payload)

    async def aclose(self) -> None:
        """结束遗留 span(挂起 / 合成根 / 异常中断),再关 TracerProvider。"""
        for run in self._runs.values():
            run.span.set_attribute("mainspring.open_at_close", True)
            run.span.end()
        self._runs.clear()
        if self.provider is not None:
            self.provider.force_flush()
            self.provider.shutdown()

    # ---------------------------------------------------------------- run 层

    def _start_run(self, event: RunEvent, payload: dict[str, Any]) -> None:
        run = self._runs.get(event.run_id)
        if run is None:
            run = _RunSpan(self._new_run_span(event, payload))
            self._runs[event.run_id] = run
        # 根 span 被子事件抢先建出时名字还是裸 run_id,run_started 到了就改成真实
        # agent 名;synthetic 占位不改名(父 run 可能永远不显式开始,如 workflow 虚拟根)
        if not run.synthetic:
            run.span.update_name(f"run {payload.get('agent_name', event.run_id)}")
        run.span.set_attribute("mainspring.agent.name", str(payload.get("agent_name", "")))
        run.span.set_attribute("mainspring.resumed", bool(payload.get("resumed", False)))

    def _finish_run(self, event: RunEvent, payload: dict[str, Any]) -> None:
        span = self._ensure_run(event)
        usage = _usage(payload.get("total_usage"))
        _usage_attributes(span, usage)
        span.set_attribute("mainspring.finish_reason", str(payload.get("finish_reason", "")))
        span.set_attribute("mainspring.status", "finished")
        if self.prices is not None and usage is not None:
            # run_finished 的 payload 不一定带 model,回退用 llm span 记下的最近模型
            model = payload.get("model") or self._models.get(event.run_id)
            if model:
                cost = self.prices.cost(str(model), usage)
                if cost is not None:
                    span.set_attribute("mainspring.cost_usd", cost)
        span.set_status(Status(StatusCode.OK))
        span.end(end_time=_ns(event.ts))
        self._runs.pop(event.run_id, None)
        self._models.pop(event.run_id, None)

    def _fail_run(self, event: RunEvent, payload: dict[str, Any]) -> None:
        span = self._ensure_run(event)
        span.set_attribute("mainspring.status", "failed")
        span.set_attribute("mainspring.exception_type", str(payload.get("exception_type", "")))
        span.set_attribute("mainspring.exception.message", str(payload.get("message_redacted", "")))
        span.set_status(Status(StatusCode.ERROR, str(payload.get("exception_type", ""))))
        span.end(end_time=_ns(event.ts))
        self._runs.pop(event.run_id, None)

    def _ensure_run(self, event: RunEvent) -> Span:
        run = self._runs.get(event.run_id)
        if run is None:
            run = _RunSpan(self._new_run_span(event, {}))
            self._runs[event.run_id] = run
        return run.span

    def _new_run_span(self, event: RunEvent, payload: dict[str, Any]) -> Span:
        parent: Span | None = None
        if event.parent_run_id is not None:
            parent = self._ensure_parent(event.parent_run_id, event.ts)
        name = f"run {payload.get('agent_name', event.run_id)}"
        span = self.tracer.start_span(
            name,
            context=None if parent is None else trace.set_span_in_context(parent),
            start_time=_ns(event.ts),
        )
        span.set_attribute("mainspring.run_id", event.run_id)
        span.set_attribute("mainspring.schema_version", event.schema_version)
        if event.parent_run_id is not None:
            span.set_attribute("mainspring.parent_run_id", event.parent_run_id)
        return span

    def _ensure_parent(self, run_id: str, ts: float) -> Span:
        """父 run 尚未出现时建 synthetic 占位根(自子事件 ts 起算),保 Jaeger 树完整。"""
        run = self._runs.get(run_id)
        if run is not None:
            return run.span
        span = self.tracer.start_span(f"run {run_id}", start_time=_ns(ts))
        span.set_attribute("mainspring.run_id", run_id)
        span.set_attribute("mainspring.synthetic", True)
        self._runs[run_id] = _RunSpan(span, synthetic=True)
        return span

    # ---------------------------------------------------------------- 子 span

    def _llm_span(self, event: RunEvent, payload: dict[str, Any]) -> None:
        model = str(payload.get("model", "unknown"))
        self._models[event.run_id] = model
        span = self._child_span(event, f"chat {model}")
        span.set_attribute("gen_ai.request.model", model)
        attempts = payload.get("attempts")
        if attempts is not None:
            span.set_attribute("mainspring.llm.attempts", int(attempts))
        finish_reason = payload.get("finish_reason")
        if finish_reason is not None:
            span.set_attribute("gen_ai.response.finish_reasons", [str(finish_reason)])
        usage = _usage(payload.get("usage"))
        _usage_attributes(span, usage)
        if self.prices is not None and usage is not None:
            cost = self.prices.cost(model, usage)
            if cost is not None:
                span.set_attribute("mainspring.cost_usd", cost)
        span.end(end_time=_ns(event.ts))

    def _tool_span(self, event: RunEvent, payload: dict[str, Any]) -> None:
        name = str(payload.get("name", "unknown"))
        span = self._child_span(event, f"tool {name}")
        span.set_attribute("mainspring.tool.name", name)
        span.set_attribute("mainspring.tool.call_id", str(payload.get("call_id", "")))
        result = payload.get("result")
        if isinstance(result, dict):
            is_error = bool(result.get("is_error", False))
            span.set_attribute("mainspring.tool.is_error", is_error)
            span.set_attribute("mainspring.tool.untrusted", bool(result.get("untrusted", False)))
            content = result.get("content")
            if isinstance(content, str):
                span.set_attribute("mainspring.tool.result_length", len(content))
            if is_error:
                span.set_status(Status(StatusCode.ERROR, "tool returned is_error"))
        span.end(end_time=_ns(event.ts))

    def _guardrail_span(self, event: RunEvent, payload: dict[str, Any]) -> None:
        name = str(payload.get("guardrail_name", "guardrail"))
        span = self._child_span(event, f"guardrail {name}")
        span.set_attribute("mainspring.guardrail.name", name)
        span.set_attribute("mainspring.guardrail.verdict", str(payload.get("verdict", "")))
        span.set_attribute("mainspring.guardrail.phase", str(payload.get("phase", "")))
        span.set_attribute("mainspring.guardrail.reason", str(payload.get("reason", "")))
        span.end(end_time=_ns(event.ts))

    def _named_span(self, event: RunEvent, prefix: str, payload: dict[str, Any], key: str) -> None:
        name = str(payload.get(key, prefix))
        span = self._child_span(event, f"{prefix} {name}")
        for item_key, value in payload.items():
            span.set_attribute(f"mainspring.{prefix}.{item_key}", _attr(value))
        span.end(end_time=_ns(event.ts))

    def _fallback_span(self, event: RunEvent, payload: dict[str, Any]) -> None:
        name = f"fallback {payload.get('from_model', '?')}->{payload.get('to_model', '?')}"
        span = self._child_span(event, name)
        for item_key, value in payload.items():
            span.set_attribute(f"mainspring.fallback.{item_key}", _attr(value))
        span.end(end_time=_ns(event.ts))

    def _child_span(self, event: RunEvent, name: str) -> Span:
        parent = self._ensure_run(event)
        span = self.tracer.start_span(
            name,
            context=trace.set_span_in_context(parent),
            start_time=_ns(event.ts),
        )
        span.set_attribute("mainspring.run_id", event.run_id)
        span.set_attribute("mainspring.step_id", event.step_id)
        span.set_attribute("mainspring.seq", event.seq)
        return span

    def _add_event(self, span: Span, event: RunEvent, payload: dict[str, Any]) -> None:
        attributes = {f"mainspring.payload.{key}": _attr(value) for key, value in payload.items()}
        span.add_event(event.type, attributes=attributes, timestamp=_ns(event.ts))


def _ns(ts: float) -> int:
    return int(ts * 1_000_000_000)


def _attr(value: Any) -> Any:
    """OTel 属性只收原语 / 原语序列;其余转 JSON 字符串(已是脱敏后的 payload)。"""
    if isinstance(value, bool | int | float | str):
        return value
    if value is None:
        return ""
    if isinstance(value, list | tuple) and all(
        isinstance(item, bool | int | float | str) for item in value
    ):
        return list(value)
    return json.dumps(value, ensure_ascii=False, default=str)


def _usage(raw: Any) -> Usage | None:
    if not isinstance(raw, dict):
        return None
    try:
        return Usage.model_validate(raw)
    except Exception:  # 事件 payload 来自外部日志时宽容处理
        return None


def _usage_attributes(span: Span, usage: Usage | None) -> None:
    if usage is None:
        return
    span.set_attribute("gen_ai.usage.input_tokens", usage.input_tokens)
    span.set_attribute("gen_ai.usage.output_tokens", usage.output_tokens)
    span.set_attribute("mainspring.usage.cache_creation_tokens", usage.cache_creation_tokens)
    span.set_attribute("mainspring.usage.cache_read_tokens", usage.cache_read_tokens)
    span.set_attribute("mainspring.usage.reasoning_tokens", usage.reasoning_tokens)


def _provider(exporter: Any, *, service_name: str, batch: bool) -> TracerProvider:
    """装配 TracerProvider:batch=True 用批量处理器(攒批导出,aclose 冲刷),
    False 用同步处理器(测试断言立即可见)。
    """
    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: service_name}))
    processor = BatchSpanProcessor(exporter) if batch else SimpleSpanProcessor(exporter)
    provider.add_span_processor(processor)
    return provider


def otlp_sink(
    endpoint: str | None = None,
    *,
    service_name: str = "mainspring",
    redact: bool = True,
    prices: Any = None,
) -> OTelSink:
    """OTLP HTTP 导出(compose 的 Jaeger 走 4318);批量处理器,run 结束由 aclose 冲刷。"""
    target = (
        endpoint
        or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
        or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
        or DEFAULT_OTLP_ENDPOINT
    )
    provider = _provider(OTLPSpanExporter(endpoint=target), service_name=service_name, batch=True)
    return OTelSink(
        provider.get_tracer("mainspring"), redact=redact, prices=prices, provider=provider
    )


def in_memory_sink(
    *, service_name: str = "mainspring", redact: bool = True, prices: Any = None
) -> tuple[OTelSink, InMemorySpanExporter]:
    """测试 / 冒烟用:立即导出的内存 span 收集器。"""
    exporter = InMemorySpanExporter()
    provider = _provider(exporter, service_name=service_name, batch=False)
    sink = OTelSink(
        provider.get_tracer("mainspring"), redact=redact, prices=prices, provider=provider
    )
    return sink, exporter
