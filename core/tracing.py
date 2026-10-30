"""追踪:TracingSink Protocol + ConsoleSink + 事件脱敏。

T1-7 落地(§2.11 / 2.4):

    TracingSink   emit(RunEvent) 最小协议;Runner 内联 await 保证 (step_id, seq) 定序
    ConsoleSink   控制台 JSONL 输出,覆盖 RunEvent 全部 type 枚举
    redact_payload 脱敏钩子:密钥与敏感字段进事件 / 序列化前统一掩码
                  (与 T1-3「api_key 只经环境变量」约定联动)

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
    """追踪出口(§2.11):Runner 内联 await,慢 sink 拖慢循环是显式代价。"""

    async def emit(self, event: RunEvent) -> None: ...


def redact_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """递归脱敏 payload 中的敏感键与 SecretStr 值,返回新字典。"""
    return {key: _redact_value(key, value) for key, value in payload.items()}


def redact_event(event: RunEvent) -> RunEvent:
    """序列化 / 外发前的事件脱敏:返回 payload 已掩码的新事件,原事件不变。"""
    return event.model_copy(update={"payload": redact_payload(event.payload)})


class ConsoleSink:
    """控制台 JSONL sink:每事件一行,覆盖 RunEvent 全部 type 枚举。"""

    def __init__(
        self,
        *,
        stream: TextIO | None = None,
        redactor: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self._stream = stream or sys.stdout
        self._redactor = redactor or redact_payload

    async def emit(self, event: RunEvent) -> None:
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
    return key.lower().replace("-", "_") in SENSITIVE_KEYS
