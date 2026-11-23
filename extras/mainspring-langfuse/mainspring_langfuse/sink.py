"""Langfuse trace 导出(E3-3):RunEvent → Langfuse trace/span 树,自托管不出网。

映射规则(与 otel 外挂同一张事件面,口径一致):

    run_started           根 trace("run <agent>")
    llm_call              trace 下 span"chat <model>"(usage / finish_reason 落 metadata)
    tool_call             span"tool <name>"(is_error → level=ERROR)
    run_finished          根 trace 收尾(total_usage 落 metadata)
    run_failed            根 trace level=ERROR

设计红线:

- **client 注入**:本外挂不 import langfuse SDK——`LangfuseSink` 消费一个极小客户面
  (start_trace / start_span / end),SDK 适配器在工厂里懒加载;CI 禁网不装 SDK 照常全绿,
  映射逻辑用 Fake client 回归,不依赖任何网络;
- **事件先脱敏**:payload 过 core `redact_payload` 再进 metadata,密钥不进面板;
- 面板是锦上添花:判定、门禁、回归对比全部走离线 harness,不依赖任何在线服务。
"""

from __future__ import annotations

from typing import Any, Protocol

from mainspring.tracing import redact_payload
from mainspring.types import RunEvent

__all__ = ["LangfuseClient", "LangfuseSink", "event_to_observation", "langfuse_sink"]


class LangfuseClient(Protocol):
    """LangfuseSink 需要的最小客户面;SDK 适配器与测试 Fake 都实现它。"""

    def start_trace(
        self, name: str, *, metadata: dict[str, Any] | None = None, session_id: str | None = None
    ) -> Any: ...

    def start_span(
        self,
        trace: Any,
        name: str,
        *,
        metadata: dict[str, Any] | None = None,
        level: str = "DEFAULT",
    ) -> Any: ...

    def end(self, observation: Any, *, metadata: dict[str, Any] | None = None) -> None: ...


def event_to_observation(
    event: RunEvent, payload: dict[str, Any]
) -> tuple[str, dict[str, Any], str] | None:
    """RunEvent → (观测名, metadata, level);与面板无关的事件返回 None。

    纯函数、零 SDK 依赖:映射逻辑在这里回归,SDK 适配器只是把结果发给服务端。
    """
    if event.type == "run_started":
        agent = str(payload.get("agent_name", "agent"))
        return f"run {agent}", {"step_id": event.step_id}, "DEFAULT"
    if event.type == "llm_call":
        model = str(payload.get("model", "unknown"))
        return f"chat {model}", dict(payload), "DEFAULT"
    if event.type == "tool_call":
        name = str(payload.get("name", "unknown"))
        result = payload.get("result")
        is_error = isinstance(result, dict) and bool(result.get("is_error"))
        return f"tool {name}", dict(payload), "ERROR" if is_error else "DEFAULT"
    if event.type == "guardrail":
        name = str(payload.get("name", "guardrail"))
        return f"guardrail {name}", dict(payload), "DEFAULT"
    if event.type in ("run_finished", "run_failed"):
        agent = str(payload.get("agent_name", "run"))
        level = "ERROR" if event.type == "run_failed" else "DEFAULT"
        return f"run {agent}", dict(payload), level
    return None  # hook / fallback / context_compact 等细节事件不上面板


class LangfuseSink:
    """TracingSink 的 Langfuse 实现:client 注入,事件面与 otel 外挂同口径。"""

    def __init__(self, client: LangfuseClient, *, redact: bool = True) -> None:
        self.client = client
        self.redact = redact
        self._traces: dict[str, Any] = {}  # run_id → 根 trace 观测

    async def emit(self, event: RunEvent) -> None:
        payload = redact_payload(event.payload) if self.redact else event.payload
        mapped = event_to_observation(event, payload)
        if mapped is None:
            return
        name, metadata, level = mapped
        run_id = event.run_id
        if event.type == "run_started":
            self._traces[run_id] = self.client.start_trace(
                name, metadata=metadata, session_id=run_id
            )
            return
        # 首个事件不是 run_started(审批恢复等):补建根 trace,树不断
        trace = self._traces.get(run_id) or self.client.start_trace(
            name, metadata=None, session_id=run_id
        )
        self._traces.setdefault(run_id, trace)
        if event.type in ("run_finished", "run_failed"):
            self.client.end(trace, metadata={**metadata, "level": level})
            self._traces.pop(run_id, None)
            return
        span = self.client.start_span(trace, name, metadata=metadata, level=level)
        self.client.end(span)


def langfuse_sink(
    *,
    public_key: str | None = None,
    secret_key: str | None = None,
    host: str = "http://127.0.0.1:3000",
) -> LangfuseSink:
    """生产工厂:懒加载 langfuse SDK(缺了给可安装提示),自托管 host 默认本机 3000。"""
    try:
        from langfuse import Langfuse
    except ImportError as exc:  # pragma: no cover - CI 不装 SDK,走不到这行
        raise ImportError(
            "langfuse SDK 未安装。面板是可选能力:"
            'pip install "mainspring-langfuse[sdk]" 后再试;'
            "不需要面板时不要装——判定与门禁全部走离线 harness,不依赖本外挂。"
        ) from exc

    try:
        # v3 有 tracing_enabled 开关;v2 没有这个参数
        client = Langfuse(
            public_key=public_key, secret_key=secret_key, host=host, tracing_enabled=True
        )
    except TypeError:
        client = Langfuse(public_key=public_key, secret_key=secret_key, host=host)
    # SDK 大版本须与自托管服务端匹配:适配器按 SDK 能力自动选择
    # (v3 用 start_span/update_trace;v2 用 .trace/.span——v2 服务端没有 v3 的 OTLP 端点)
    adapter: LangfuseClient = (
        _SdkV3Adapter(client) if hasattr(client, "start_span") else _SdkV2Adapter(client)
    )
    return LangfuseSink(adapter)


class _SdkV3Adapter:
    """SDK 适配器(langfuse 3.x):观测面适配到 LangfuseClient 协议。

    v3 API:根观测 = client.start_span(即开新 trace,session 用 update_trace 落);
    子观测 = span.start_span;level 用 span.update(level=...) 设置;
    收尾 = update(metadata) + end()。SDK 升级只改这一个类。
    """

    def __init__(self, sdk: Any) -> None:
        self._sdk = sdk

    def start_trace(
        self, name: str, *, metadata: dict[str, Any] | None = None, session_id: str | None = None
    ) -> Any:
        root = self._sdk.start_span(name=name, metadata=metadata)
        if session_id:
            root.update_trace(session_id=session_id)
        return root

    def start_span(
        self,
        trace: Any,
        name: str,
        *,
        metadata: dict[str, Any] | None = None,
        level: str = "DEFAULT",
    ) -> Any:
        span = trace.start_span(name=name, metadata=metadata)
        if level != "DEFAULT":
            span.update(level=level)
        return span

    def end(self, observation: Any, *, metadata: dict[str, Any] | None = None) -> None:
        if metadata:
            observation.update(metadata=metadata)
        # v2 的 trace 观测(StatefulTraceClient)没有 end(),用 update 收尾
        if hasattr(observation, "end"):
            observation.end()


class _SdkV2Adapter:
    """SDK 适配器(langfuse 2.x,自托管 v2 服务端):.trace / .span / update / end。

    v2 API:根观测 = client.trace(session_id 原生支持);子观测 = trace.span;
    level / metadata 用 span.update 设置;收尾 = end()(metadata 已在 update 落过)。
    """

    def __init__(self, sdk: Any) -> None:
        self._sdk = sdk

    def start_trace(
        self, name: str, *, metadata: dict[str, Any] | None = None, session_id: str | None = None
    ) -> Any:
        return self._sdk.trace(name=name, metadata=metadata, session_id=session_id)

    def start_span(
        self,
        trace: Any,
        name: str,
        *,
        metadata: dict[str, Any] | None = None,
        level: str = "DEFAULT",
    ) -> Any:
        span = trace.span(name=name, metadata=metadata)
        if level != "DEFAULT":
            span.update(level=level)
        return span

    def end(self, observation: Any, *, metadata: dict[str, Any] | None = None) -> None:
        if metadata:
            observation.update(metadata=metadata)
        # v2 的 trace 观测(StatefulTraceClient)没有 end(),用 update 收尾
        if hasattr(observation, "end"):
            observation.end()
