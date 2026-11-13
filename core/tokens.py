"""Token 计数(T2-5):预算与上下文压缩的公共分母。

    TokenCounter        Protocol:count(文本)/ count_messages(消息序列)
    CharEstimateCounter 字符估算兜底:CJK 约 1 字 1 token、ASCII 约 4 字符 1 token,
                        数学上界宽松但零依赖、永不影响主流程
    TiktokenCounter     tiktoken 精确后端:编码器懒加载(未装依赖即报错并给安装提示)
    default_counter     默认策略:装了就精确,没装就估算——core 依赖红线不被打破

误差口径(T2-5 验收要求「测试记录误差范围」):以本机 Ollama qwen3:14b 的真实
`usage.input_tokens` 为参考(含 chat template 开销,故估算天然略偏高),实测
中文 47 字符(44 CJK + 3 ASCII)→ 真实 44 tokens / 估算 45(+2%);
英文 137 字符 → 真实 37 / 估算 39(+5%);回归用例锁 ±25%。
参考值复现命令见 tests/test_tokens.py 模块 docstring。

为什么不让 core 强依赖 tiktoken:tokenizer 是「精度增强」而非「正确性前提」——预算与压缩
只需要有界的估计值;精确值来自 provider 回传的 Usage(真实计费口径),两者不冲突。
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Protocol, cast

from .errors import MainspringError
from .providers.base import lazy_import
from .types import Message

__all__ = [
    "CharEstimateCounter",
    "TiktokenCounter",
    "TokenCounter",
    "count_cjk",
    "default_counter",
]

_logger = logging.getLogger("mainspring.tokens")

# 估算常量(2026-10-30 实测标定,见模块 docstring)
_ASCII_CHARS_PER_TOKEN = 4.0
_CJK_TOKENS_PER_CHAR = 1.0
_MESSAGE_OVERHEAD = 4  # 每条消息的 role / 分隔符格式开销
_CACHE_SIZE = 4096


class TokenCounter(Protocol):
    """token 计数抽象(§2.5 ContextPolicy 与 T2-4 预算共用)。

    口径:只算「送进模型的输入侧」——每条消息正文 + 每条固定开销 + tool_calls 的名称
    与参数;thinking 字段与图像等非文本 Part 不计入。返回值只需有界正确,不承诺与
    provider 计费口径一致——后者以回传的 Usage 为准。
    """

    def count(self, text: str) -> int: ...

    def count_messages(self, messages: Sequence[Message]) -> int: ...


def count_cjk(text: str) -> int:
    """CJK 字符数:汉字 / 日文假名 / 全角标点按字计 token(与 BPE 实测接近)。"""
    return sum(1 for char in text if _is_cjk(char))


def _is_cjk(char: str) -> bool:
    code = ord(char)
    return (
        0x4E00 <= code <= 0x9FFF  # CJK 统一汉字
        or 0x3400 <= code <= 0x4DBF  # 扩展 A
        or 0x3040 <= code <= 0x30FF  # 日文假名
        or 0xAC00 <= code <= 0xD7AF  # 韩文音节
        or 0x3000 <= code <= 0x303F  # CJK 标点
        or 0xFF00 <= code <= 0xFFEF  # 全角字符
    )


@lru_cache(maxsize=_CACHE_SIZE)
def _estimate(text: str, cjk_tokens_per_char: float, chars_per_token: float) -> int:
    """估算(带缓存):同一文本重复计数不重算——压缩阈值判断会高频调用。"""
    if not text:
        return 0
    cjk = count_cjk(text)
    ascii_like = len(text) - cjk
    return math.ceil(cjk * cjk_tokens_per_char + ascii_like / chars_per_token)


@dataclass(frozen=True)
class CharEstimateCounter:
    """字符估算计数器:零依赖兜底,误差实测 ±25% 以内(见模块 docstring)。

    三个参数是标定口而非随意项:不同模型 tokenizer 的 CJK / ASCII 比率不同,换目标
    模型后若偏差超出验收线,按实测重新标定常量,而不是改算法。
    """

    chars_per_token: float = _ASCII_CHARS_PER_TOKEN
    cjk_tokens_per_char: float = _CJK_TOKENS_PER_CHAR
    per_message_overhead: int = _MESSAGE_OVERHEAD

    def count(self, text: str) -> int:
        return _estimate(text, self.cjk_tokens_per_char, self.chars_per_token)

    def count_messages(self, messages: Sequence[Message]) -> int:
        total = 0
        for message in messages:
            total += self.count(message.text_content()) + self.per_message_overhead
            if message.tool_calls:
                # 工具调用的名称与参数原样进入下一轮请求,必须计入
                total += self.count(
                    json.dumps(
                        [[call.name, call.arguments] for call in message.tool_calls],
                        ensure_ascii=False,
                    )
                )
        return total


class _Encoder(Protocol):
    """tiktoken 编码器的最小使用面(encode → token id 序列)。"""

    def encode(self, text: str) -> Sequence[int]: ...


class TiktokenCounter:
    """tiktoken 精确计数器:编码器构造时一次性加载(core 依赖红线内的懒加载)。

    构造即加载是刻意的:依赖缺失在实例化时立刻暴露,而不是首次 count 时才炸——
    default_counter 正是捕获该失败降级到字符估算。
    """

    def __init__(
        self,
        encoding: str = "cl100k_base",
        *,
        encoder_factory: Callable[[str], _Encoder] | None = None,
        per_message_overhead: int = _MESSAGE_OVERHEAD,
    ) -> None:
        self.encoding = encoding
        self.per_message_overhead = per_message_overhead
        self._encoder: _Encoder = (encoder_factory or _load_encoder)(encoding)

    def count(self, text: str) -> int:
        if not text:
            return 0
        return len(self._encoder.encode(text))

    def count_messages(self, messages: Sequence[Message]) -> int:
        total = 0
        for message in messages:
            total += self.count(message.text_content()) + self.per_message_overhead
            if message.tool_calls:
                total += self.count(
                    json.dumps(
                        [[call.name, call.arguments] for call in message.tool_calls],
                        ensure_ascii=False,
                    )
                )
        return total


def _load_encoder(encoding: str) -> _Encoder:
    """懒加载 tiktoken:未安装时报安装提示,而不是裸 ImportError。"""
    module = lazy_import("tiktoken", extra="tiktoken")
    return cast(_Encoder, module.get_encoding(encoding))


def default_counter() -> TokenCounter:
    """默认计数器:装了 tiktoken 用精确值,否则字符估算兜底(永不阻断主流程)。

    T21:降级不再静默(与 T3-11 软需求降级同一纪律)。字符估算的误差会直接影响
    预算与压缩时机,不含警告就是「功能看着正常、行为悄悄变了」。
    """
    try:
        return TiktokenCounter()
    except MainspringError as exc:
        _logger.warning(
            "tiktoken 不可用,token 计数降级为字符估算 error=%s",
            type(exc).__name__,
        )
        return CharEstimateCounter()
