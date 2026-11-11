"""RunEvent → AG-UI 协议事件映射层(ADR-016,T11-2)。

纯映射:事件进、协议 dict 出,零 IO、零第三方依赖——不引 ag-ui SDK,理由见
ADR-016(映射面只有 9 类,SDK 换来的 pydantic 校验抵不过依赖红线)。协议版本
锁定 AG-UI ``protocolVersion="1.0"``;wire 字段名按 AG-UI 惯例 camelCase。

两条数据源硬口径(ADR-016 定案,前端必须知道):
1. ``TOOL_CALL_ARGS`` 的 delta 只来自模型流分片(与 provider 逐帧一致,拼接即全文);
   非流式运行没有模型流,START 照发但 ARGS 缺省——前端参数区按「无模型流」降级,
   diff 渲染的主数据源是 ``TOOL_CALL_RESULT.content``(payload 结构化字段)。
2. core 的运维审计事件(llm_call / hook / guardrail / model_fallback / context_compact)
   不进前端协议,映射为空;人工审批走 CUSTOM 扩展事件,不用 RUN_FINISHED(interrupt)
   ——挂起不终止 run,approve 后同一 run_id 续跑。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from mainspring.types import RunEvent

__all__ = [
    "PROTOCOL_VERSION",
    "AguiEncoder",
    "encode_run",
]

PROTOCOL_VERSION = "1.0"

PENDING_EVENT = "mainspring.approval_pending"
RESOLVED_EVENT = "mainspring.approval_resolved"

# 审计面事件:trace 有价值、前端无消费场景,映射为空(ADR-016「不映射面」)
_AUDIT_ONLY = frozenset({"llm_call", "hook", "guardrail", "model_fallback", "context_compact"})


def _message_id(run_id: str, n: int) -> str:
    # messageId 必须跨 run 唯一:前端聊天区按 id 匹配追加文本,若每个 run 都从
    # msg-1 起计,第二次交互的 delta 会同时命中两次 run 的同 id 气泡(实测_bug:
    # 回答追加在第一次回答气泡后)。以 run_id 为命名空间是 AG-UI 唯一性语义的正解。
    return f"{run_id}-msg-{n}"


class _ToolFrame:
    """一个 index 的工具调用流式状态:id/name 逐帧补齐,args 先到先缓存。"""

    def __init__(self) -> None:
        self.id: str | None = None
        self.name: str | None = None
        self.args_buffer: str = ""
        self.started = False


class AguiEncoder:
    """单 run 的有状态编码器(无 IO):维护文本消息与工具调用的开合框架。

    流式入口逐事件调用 :meth:`encode`(调用方保证按 (step_id, seq) 有序);
    批量回放入口用 :func:`encode_run`(先排序再喂)。同键 (step_id, seq) 按输入
    序稳定排序——挂起恢复路径 seq 会重排,不做全局唯一假设(core §2.4 口径)。
    """

    def __init__(self, *, thread_id: str, run_id: str) -> None:
        self._thread = thread_id
        self._run_id = run_id
        self._msg_count = 0
        self._message_open = False
        self._frames: list[_ToolFrame] = []
        self._last_step: int | None = None

    # ------------------------------------------------------------------ frame

    def _reset_frames_for_step(self, step_id: int) -> None:
        """跨步重置流式 frame:一轮模型调用的 index 从 0 重新计。

        内核口径:一次「步」= 一次模型调用 + 该轮 tool_calls 的执行回填(同一
        step_id);下一轮 start_step 换新 id。不重置会让第 N 轮的 index 0 复用
        第 1 轮的 frame(started=True),后续调用永远补不出 TOOL_CALL_START——
        T12-2 结构回归(五工具录制)揪出。
        """
        if self._last_step is not None and step_id != self._last_step:
            self._frames = []
        self._last_step = step_id

    def _close_message(self) -> list[dict[str, Any]]:
        if not self._message_open:
            return []
        self._message_open = False
        return [
            {"type": "TEXT_MESSAGE_END", "messageId": _message_id(self._run_id, self._msg_count)}
        ]

    def _ensure_started(self, frame: _ToolFrame) -> list[dict[str, Any]]:
        if frame.started or frame.id is None or frame.name is None:
            return []
        frame.started = True
        events: list[dict[str, Any]] = [
            {
                "type": "TOOL_CALL_START",
                "toolCallId": frame.id,
                "toolCallName": frame.name,
            }
        ]
        if frame.args_buffer:
            events.append(
                {"type": "TOOL_CALL_ARGS", "toolCallId": frame.id, "delta": frame.args_buffer}
            )
            frame.args_buffer = ""
        return events

    # ----------------------------------------------------------------- encode

    def encode(self, event: RunEvent) -> list[dict[str, Any]]:
        """单事件映射:返回 0..n 条 AG-UI 事件(dict,camelCase wire 字段)。"""
        self._reset_frames_for_step(event.step_id)
        if event.type == "run_started":
            return [
                {
                    "type": "RUN_STARTED",
                    "threadId": self._thread,
                    "runId": event.run_id,
                    "protocolVersion": PROTOCOL_VERSION,
                }
            ]
        if event.type == "llm_delta":
            return self._encode_delta(event.payload.get("delta") or {})
        if event.type == "tool_call":
            return self._encode_tool_backfill(event.payload)
        if event.type in {"approval_pending", "approval_resolved"}:
            # 审批即挂起边界:恢复后是新模型轮次,当前文本消息收口,新轮开新 messageId
            name = PENDING_EVENT if event.type == "approval_pending" else RESOLVED_EVENT
            return [
                *self._close_message(),
                {"type": "CUSTOM", "name": name, "value": dict(event.payload)},
            ]
        if event.type == "run_finished":
            return [
                *self._close_message(),
                {
                    "type": "RUN_FINISHED",
                    "threadId": self._thread,
                    "runId": event.run_id,
                    "result": event.payload.get("finish_reason"),
                    # 扩展字段(T12-4 注记):total_usage 是 run 全程用量聚合,
                    # 口径 = Usage.budget_tokens(缓存读写计入);前端预算条数据源
                    "usage": event.payload.get("total_usage"),
                },
            ]
        if event.type == "run_failed":
            return [
                *self._close_message(),
                {
                    "type": "RUN_ERROR",
                    "message": str(event.payload.get("message_redacted", "")),
                    "code": str(event.payload.get("exception_type", "")),
                },
            ]
        if event.type in _AUDIT_ONLY:
            return []
        # 事件面已定稿(RunEventType Literal),走到这里说明协议映射漏了新类型:
        # fail-closed,前端不许静默吞事件——加映射 + 过快照是唯一出路。
        raise ValueError(f"AG-UI 映射未覆盖 RunEvent 类型:{event.type}")

    def _encode_delta(self, delta: dict[str, Any]) -> list[dict[str, Any]]:
        kind = delta.get("type")
        if kind == "text":
            text = delta.get("text") or ""
            if not self._message_open:
                self._msg_count += 1
                self._message_open = True
                start: dict[str, Any] = {
                    "type": "TEXT_MESSAGE_START",
                    "messageId": _message_id(self._run_id, self._msg_count),
                    "role": "assistant",
                }
                content: dict[str, Any] = {
                    "type": "TEXT_MESSAGE_CONTENT",
                    "messageId": _message_id(self._run_id, self._msg_count),
                    "delta": text,
                }
                return [start, content]
            return [
                {
                    "type": "TEXT_MESSAGE_CONTENT",
                    "messageId": _message_id(self._run_id, self._msg_count),
                    "delta": text,
                }
            ]
        if kind == "tool_call":
            raw = delta.get("tool_call") or {}
            index = int(raw.get("index", 0))
            while len(self._frames) <= index:
                self._frames.append(_ToolFrame())
            frame = self._frames[index]
            if raw.get("id") is not None:
                frame.id = str(raw["id"])
            if raw.get("name") is not None:
                frame.name = str(raw["name"])
            events = self._ensure_started(frame)
            arguments = raw.get("arguments")
            if arguments:
                if frame.started:
                    events.append(
                        {"type": "TOOL_CALL_ARGS", "toolCallId": frame.id, "delta": str(arguments)}
                    )
                else:
                    frame.args_buffer += str(arguments)
            return events
        if kind == "finish":
            return self._close_message()
        # thinking / usage 分片:Reasoning 是 AG-UI 扩展面、usage 由 RUN_FINISHED 汇总
        return []

    def _encode_tool_backfill(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """工具执行回填:先补齐 START/ARGS(非流式无模型流),再 END + RESULT。

        ARGS 口径见模块 docstring:回填事件的 payload 不含 arguments(数据源只有
        模型流),缺流时 ARGS 不发,不伪造。
        """
        call_id = str(payload.get("call_id", ""))
        name = str(payload.get("name", ""))
        result = payload.get("result") or {}
        events = self._close_message()
        frame = next((f for f in self._frames if f.id == call_id), None)
        if frame is None:
            frame = _ToolFrame()
            frame.id = call_id
            frame.name = name
            self._frames.append(frame)
        if not frame.started and frame.id is not None and frame.name:
            events.extend(self._ensure_started(frame))
        if frame.id is not None:
            events.append({"type": "TOOL_CALL_END", "toolCallId": frame.id})
            events.append(
                {
                    "type": "TOOL_CALL_RESULT",
                    "toolCallId": frame.id,
                    "content": str(result.get("content", "")),
                    "role": "tool",
                    # AG-UI 1.0 无错误语义位,is_error 是内核 ToolResult 权威字段;
                    # 以扩展字段透出(T12-2 错误卡片数据源,ADR-016 扩展注记)
                    "isError": bool(result.get("is_error", False)),
                }
            )
        return events


def encode_run(events: Iterable[RunEvent], *, thread_id: str) -> list[dict[str, Any]]:
    """批量回放入口:按 (step_id, seq) 稳定排序后逐事件编码。

    乱序注入安全:输入顺序不影响输出(同键按出现序);这是协议硬约束——
    SSE 断线重连的游标回放走的也是这条路径。run_id 取自事件本身(RunEvent
    全员携带),messageId 以它为命名空间保证跨 run 唯一。
    """
    ordered = sorted(events, key=lambda item: (item.step_id, item.seq))
    if not ordered:
        return []
    encoder = AguiEncoder(thread_id=thread_id, run_id=ordered[0].run_id)
    out: list[dict[str, Any]] = []
    for event in ordered:
        out.extend(encoder.encode(event))
    return out
