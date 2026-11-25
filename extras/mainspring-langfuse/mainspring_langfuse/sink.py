"""Langfuse 导出(E3-3 trace + E3-4 score):RunEvent → trace/span 树,评估分数回写 trace。

映射规则(与 otel 外挂同一张事件面,口径一致):

    run_started           根 trace("run <agent>")
    llm_call              trace 下 span"chat <model>"(usage / finish_reason 落 metadata)
    tool_call             span"tool <name>"(is_error → level=ERROR)
    run_finished          根 trace 收尾(total_usage 落 metadata)
    run_failed            根 trace level=ERROR

score 出口:

    sink.trace_id_for_run(run_id)  → 32 位 hex,收尾后仍可查(写分必须拿到它们)
    sink.score_run(run_id, name=..., value=..., score_id=...)  → 幂等写入

设计红线:

- **client 注入**:本外挂不 import langfuse SDK——`LangfuseSink` 消费一个极小客户面
  (start_trace / start_span / end / trace_id / create_score / flush / close),SDK 适配器在
  工厂里懒加载;CI 禁网不装 SDK 照常全绿,映射逻辑用 Fake client 回归;
- **事件先脱敏**:payload 过 core `redact_payload` 再进 metadata,密钥不进面板;
- **面板是锦上添花**:判定、门禁、回归对比全部走离线 harness,不依赖任何在线服务;
- **SDK v4/v5 共用一套手动观测接口**:`start_observation` + `propagate_attributes`,
  trace_id 由本外挂生成并经 `trace_context` 注入,收尾后仍在 sink 里留档。
"""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from typing import Any, Literal, Protocol

from mainspring.tracing import redact_payload
from mainspring.types import RunEvent

__all__ = [
    "SCORE_NAMES",
    "LangfuseClient",
    "LangfuseSink",
    "event_to_observation",
    "langfuse_sink",
]

# 评估回写的固定分面(名字进 Langfuse 面板即成列,改名等于丢历史)
SCORE_NAMES = ("judge_quality", "deterministic_pass", "end_state_pass", "pass_k", "cost_tokens")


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

    def trace_id(self, observation: Any) -> str | None: ...

    def create_score(
        self,
        *,
        name: str,
        value: float | str,
        trace_id: str,
        data_type: str = "NUMERIC",
        comment: str | None = None,
        score_id: str | None = None,
    ) -> None: ...

    def flush(self) -> None: ...

    def close(self) -> None: ...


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
        self._traces: dict[str, Any] = {}  # run_id → 根观测(活跃期)
        self._trace_ids: dict[str, str] = {}  # run_id → trace_id(收尾后留档,供写分)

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
            trace_id = self.client.trace_id(self._traces[run_id])
            if trace_id:
                self._trace_ids[run_id] = trace_id
            return
        # 首个事件不是 run_started(审批恢复等):补建根 trace,树不断
        trace = self._traces.get(run_id)
        if trace is None:
            trace = self.client.start_trace(name, metadata=None, session_id=run_id)
            self._traces[run_id] = trace
            trace_id = self.client.trace_id(trace)
            if trace_id:
                self._trace_ids[run_id] = trace_id
        if event.type in ("run_finished", "run_failed"):
            self.client.end(trace, metadata={**metadata, "level": level})
            self._traces.pop(run_id, None)  # 只清活跃句柄,trace_id 留档
            return
        span = self.client.start_span(trace, name, metadata=metadata, level=level)
        self.client.end(span)

    def trace_id_for_run(self, run_id: str) -> str | None:
        """run_id → Langfuse trace_id;run_finished 之后仍可查。"""
        return self._trace_ids.get(run_id)

    @property
    def trace_ids(self) -> dict[str, str]:
        """只读快照(拷贝):批量导出/反哺数据集时用它,别改内部登记。"""
        return dict(self._trace_ids)

    def score_run(
        self,
        run_id: str,
        *,
        name: str,
        value: float | str,
        data_type: str = "NUMERIC",
        comment: str | None = None,
        score_id: str | None = None,
    ) -> str:
        """把评估分数写到这条 run 的 trace;返回写入用的 score_id(幂等键)。

        缺 trace_id 时显式报错——静默丢分比失败更难查。重复调用同一 score_id
        会覆盖同一条 score,重跑报告不会在面板上堆出多条假样本。
        """
        trace_id = self._trace_ids.get(run_id)
        if trace_id is None:
            raise LookupError(f"run {run_id!r} 没有 Langfuse trace_id:先 emit run_started 再写分")
        sid = score_id or f"{run_id}:{name}"
        self.client.create_score(
            name=name,
            value=value,
            trace_id=trace_id,
            data_type=data_type,
            comment=comment,
            score_id=sid,
        )
        return sid

    def flush(self) -> None:
        """短生命周期脚本收尾必调:Langfuse SDK 默认异步批处理,不 flush 会丢尾帧。"""
        self.client.flush()

    def close(self) -> None:
        """先 flush 再关 SDK;可重复调用,适合 `with langfuse_sink() as sink:`。"""
        try:
            self.client.flush()
        finally:
            self.client.close()

    def __enter__(self) -> LangfuseSink:
        return self

    def __exit__(self, *_exc: object) -> Literal[False]:
        self.close()
        return False


def langfuse_sink(
    *,
    public_key: str | None = None,
    secret_key: str | None = None,
    host: str = "http://127.0.0.1:3000",
) -> LangfuseSink:
    """生产工厂:懒加载 langfuse SDK(缺了给可安装提示),自托管 host 默认本机 3000。

    要求 SDK v4/v5 与服务端 v4.59+(v5 的硬门槛);老 v2/v3 栈请用旧版本外挂。
    """
    try:
        from langfuse import Langfuse
    except ImportError as exc:  # pragma: no cover - CI 不装 SDK,走不到这行
        raise ImportError(
            "langfuse SDK 未安装。面板是可选能力:"
            'pip install "mainspring-langfuse[sdk]" 后再试;'
            "不需要面板时不要装——判定与门禁全部走离线 harness,不依赖本外挂。"
        ) from exc

    sdk = Langfuse(public_key=public_key, secret_key=secret_key, host=host, tracing_enabled=True)
    return LangfuseSink(_SdkAdapter(sdk))


def _flat_metadata(metadata: dict[str, Any] | None) -> dict[str, str] | None:
    """SDK v4+ 只收 str→str 且 value ≤200 字符;这里先压平,别让 SDK 边打 warning 边丢字段。"""
    if not metadata:
        return None
    return {str(key): str(value)[:200] for key, value in metadata.items() if value is not None}


class _SdkAdapter:
    """SDK v4/v5 手动观测适配器:observation-first,一套接口吃两个大版本。

    v4 起 `start_span` 改名 `start_observation`、`update_trace` 拆成
    `propagate_attributes`;v5 沿用同一组入口(`create_score` / `flush` 未变,
    关停走 `shutdown()`)。trace_context 自造 trace_id,保证 emit 结束就能拿到出口。
    """

    def __init__(self, sdk: Any) -> None:
        from langfuse import propagate_attributes
        from langfuse.types import TraceContext

        self._sdk = sdk
        self._propagate = propagate_attributes
        self._trace_context = TraceContext
        self._sessions: dict[int, str | None] = {}

    def _attrs(self, session_id: str | None) -> Any:
        return self._propagate(session_id=session_id) if session_id else nullcontext()

    def start_trace(
        self, name: str, *, metadata: dict[str, Any] | None = None, session_id: str | None = None
    ) -> Any:
        trace_id = uuid.uuid4().hex
        with self._attrs(session_id):
            root = self._sdk.start_observation(
                name=name,
                metadata=_flat_metadata(metadata),
                trace_context=self._trace_context(trace_id=trace_id),
            )
        self._sessions[id(root)] = session_id
        return root

    def start_span(
        self,
        trace: Any,
        name: str,
        *,
        metadata: dict[str, Any] | None = None,
        level: str = "DEFAULT",
    ) -> Any:
        with self._attrs(self._sessions.get(id(trace))):
            return trace.start_observation(
                name=name,
                metadata=_flat_metadata(metadata),
                level=level if level != "DEFAULT" else None,
            )

    def end(self, observation: Any, *, metadata: dict[str, Any] | None = None) -> None:
        flat = dict(_flat_metadata(metadata) or {})
        level = flat.pop("level", None)  # sink 把 level 塞在 metadata 里,这里归位
        if level:
            observation.update(level=level)
        if flat:
            observation.update(metadata=flat)
        observation.end()

    def trace_id(self, observation: Any) -> str | None:
        return getattr(observation, "trace_id", None)

    def create_score(
        self,
        *,
        name: str,
        value: float | str,
        trace_id: str,
        data_type: str = "NUMERIC",
        comment: str | None = None,
        score_id: str | None = None,
    ) -> None:
        self._sdk.create_score(
            name=name,
            value=value,
            trace_id=trace_id,
            data_type=data_type,
            comment=comment,
            score_id=score_id,
        )

    def flush(self) -> None:
        self._sdk.flush()

    def close(self) -> None:
        shutdown = getattr(self._sdk, "shutdown", None)
        if shutdown is not None:
            shutdown()
        else:  # pragma: no cover - v4/v5 都有 shutdown,留给未来版本兜底
            self._sdk.flush()
