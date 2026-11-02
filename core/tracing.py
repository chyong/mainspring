"""追踪:TracingSink Protocol + ConsoleSink + 事件脱敏。

T1-7 落地(§2.11 / 2.4):

    TracingSink   emit(RunEvent) 最小协议;Runner 内联 await 保证 (step_id, seq) 定序
    ConsoleSink   控制台 JSONL 输出,覆盖 RunEvent 全部 type 枚举
    redact_payload 脱敏钩子:密钥与敏感字段进事件 / 序列化前统一掩码
                  (与 T1-3「api_key 只经环境变量」约定联动)

数据流:Runner 在循环关键步内联 await sink.emit(不排队、不另起任务),事件按产生顺序到达,
sink 端只消费、不复算定序。由此换来两条必须守住的约定:一是慢 sink 直接拖慢运行、emit 抛
错沿 await 打断本次 run——吞错 / 限速 / 异步落盘由 sink 实现自行兜;二是脱敏先于任何外发,
ConsoleSink 默认挂 redact_payload,自实现 sink 必须同样把脱敏放进写路径,不能指望调用方。

OTel 导出为外挂(extras/mainspring-otel,T4-4),core 不依赖。
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any, Protocol, TextIO

from pydantic import SecretStr

from .types import RunEvent

__all__ = ["ConsoleSink", "TracingSink", "redact_event", "redact_payload"]

_REDACTED = "***"
# 精确匹配(小写、`-` 归一为 `_`);不做子串匹配,避免误伤 output_tokens / cache_read_tokens
SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "access_token",
        "refresh_token",
        "id_token",
        "token",
        "secret",
        "client_secret",
        "password",
        "credential",
        "credentials",
    }
)


class TracingSink(Protocol):
    """追踪出口(§2.11):Runner 内联 await,慢 sink 拖慢循环是显式代价。

    结构化子类型:实现方无需继承本 Protocol,提供同签名 emit 即视为合规;吞错、缓冲、
    异步化均由实现内部决定,Protocol 层不做任何兜底。
    """

    async def emit(self, event: RunEvent) -> None: ...


def redact_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """递归脱敏 payload 中的敏感键与 SecretStr 值,返回新字典。

    只向下深入 dict / list / tuple,其余标量原样返回;原 payload 不被修改——事件源仍持
    原值,外发侧拿到的是掩码副本。键名匹配口径见 _is_sensitive 与 SENSITIVE_KEYS。
    """
    return {key: _redact_value(key, value) for key, value in payload.items()}


def redact_event(event: RunEvent) -> RunEvent:
    """序列化 / 外发前的事件脱敏:返回 payload 已掩码的新事件,原事件不变。"""
    return event.model_copy(update={"payload": redact_payload(event.payload)})


class ConsoleSink:
    """控制台 JSONL sink:每事件一行,覆盖 RunEvent 全部 type 枚举。

    字段固定 7 个(run_id / parent_run_id / step_id / seq / type / payload / ts)且顺序
    稳定,便于 grep 与逐行 diff;default=str 兜底 payload 里的非 JSON 原生类型(如
    datetime、枚举),单条事件序列化失败不应中断运行循环。
    """

    def __init__(
        self,
        *,
        stream: TextIO | None = None,
        redactor: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        # stream 缺省 stdout;redactor 缺省 redact_payload,可注入自定义脱敏(测试用 no-op)
        self._stream = stream or sys.stdout
        self._redactor = redactor or redact_payload

    async def emit(self, event: RunEvent) -> None:
        """单事件一行 JSONL:payload 先过 redactor 掩码再写出,flush 保证崩溃前不丢尾行。"""
        record = {
            "run_id": event.run_id,
            "parent_run_id": event.parent_run_id,
            "step_id": event.step_id,
            "seq": event.seq,
            "type": event.type,
            "payload": self._redactor(event.payload),
            "ts": event.ts,
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        print(line, file=self._stream, flush=True)


def _redact_value(key: str, value: Any) -> Any:
    """单值脱敏:键名命中或 SecretStr 类型 → 整值掩码;dict / list / tuple 递归;标量原样。

    list / tuple 元素以空 key 递归——元素本身没有键名,只能靠 SecretStr 类型或内层 dict
    的键名命中,普通字符串因此不会被误掩。
    """
    if _is_sensitive(key):
        return _REDACTED
    if isinstance(value, SecretStr):
        return _REDACTED
    if isinstance(value, dict):
        return redact_payload(value)
    if isinstance(value, list):
        return [_redact_value("", item) for item in value]
    if isinstance(value, tuple):
        return [_redact_value("", item) for item in value]
    return value


def _is_sensitive(key: str) -> bool:
    """键名归一(小写 + `-` 归一为 `_`)后精确匹配;为何不做子串匹配见 SENSITIVE_KEYS 注释。"""
    return key.lower().replace("-", "_") in SENSITIVE_KEYS
