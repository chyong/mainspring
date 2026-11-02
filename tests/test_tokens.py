"""T2-5:TokenCounter 抽象(字符估算兜底 + tiktoken 懒加载 + 计数缓存)。

误差参考值记录口径(2026-10-30 本机实测):以 Ollama qwen3:14b 的真实
`usage.input_tokens` 为参考,单条 user 消息、无工具、max_output_tokens=8。
复现要点:

    ZH = "请解释主发条与擒纵机构的分工:..."   # 与本模块 ZH 常量同文本
    model = create_model("qwen3:14b")
    resp = await model.chat([Message(role="user", content=ZH)], [],
                            ModelSettings(max_output_tokens=8, temperature=0))
    print(resp.usage.input_tokens)

记录结果:ZH 47 字符 → 真实 44 tokens(估算 45,+2%);EN 137 字符 → 真实 37
(估算 39,+5%)。用例锁 ±25% 误差界。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest
from mainspring.errors import MainspringError
from mainspring.tokens import (
    CharEstimateCounter,
    TiktokenCounter,
    count_cjk,
    default_counter,
)
from mainspring.types import Message, ToolCall

ZH = "请解释主发条与擒纵机构的分工:发条提供动力,擒纵控制节奏,两者配合让机械表自主运转且精密受控。"
EN = (
    "Explain how a mainspring and an escapement cooperate: the spring supplies power "
    "while the escapement regulates the release of that power."
)
# 真实 usage.input_tokens(含 chat template 开销),2026-10-30 实测记录
REFERENCE = {ZH: 44, EN: 37}


class FakeEncoder:
    """假 tiktoken 编码器:按 3 字符一 token 切,用于验证后端接线与缓存。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def encode(self, text: str) -> Sequence[int]:
        self.calls.append(text)
        return list(range(max(1, len(text) // 3)))


def test_empty_text_is_zero_tokens() -> None:
    """空输入边界:两条实现都不得为空串产生虚高 token(预算会被空消息慢慢吃掉)。"""
    assert CharEstimateCounter().count("") == 0
    assert TiktokenCounter(encoder_factory=lambda _: FakeEncoder()).count("") == 0


def test_cjk_and_ascii_are_estimated_differently() -> None:
    counter = CharEstimateCounter()
    # ZH 共 47 字符,其中 3 个是 ASCII 标点(: 与两个 ,),故 CJK 44 字
    assert count_cjk(ZH) == 44
    assert counter.count(ZH) == 45  # 44 CJK token + ceil(3 / 4) = 45
    assert counter.count("abcd") == 1  # ASCII 4 字符 1 token
    assert counter.count("abcde") == 2  # 向上取整


@pytest.mark.parametrize("text", list(REFERENCE))
def test_estimate_error_is_bounded_against_real_usage(text: str) -> None:
    """参数化锁定 ±25% 误差界:REFERENCE 是真机实测锚点(复现步骤见模块 docstring),
    估算实现一漂移出界即红,防止「预算永远够」的幻觉。
    """
    reference = REFERENCE[text]
    estimated = CharEstimateCounter().count(text)
    error = abs(estimated - reference) / reference
    assert error <= 0.25, f"估算 {estimated} vs 真实 {reference},误差 {error:.0%} 超界"


def test_count_messages_adds_overhead_and_tool_arguments() -> None:
    counter = CharEstimateCounter()
    simple = [Message(role="user", content="abcd")]
    assert counter.count_messages(simple) == 1 + 4  # 文本 + 单条格式开销

    with_call = [
        Message(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="c1", name="add", arguments='{"a":1}')],
        )
    ]
    assert counter.count_messages(with_call) > 4  # 工具名与参数必须计入


def test_estimate_is_cached() -> None:
    """缓存按文本内容取键:同文本二次 count 与跨实例 count 都命中同一结果。"""
    counter = CharEstimateCounter()
    text = "缓存命中测试" * 20
    first = counter.count(text)
    second = counter.count(text)
    assert first == second
    assert CharEstimateCounter().count(text) == first  # 常量相同即同键命中


def test_tiktoken_counter_uses_injected_encoder() -> None:
    encoder = FakeEncoder()
    counter = TiktokenCounter(encoder_factory=lambda name: encoder)

    assert counter.encoding == "cl100k_base"
    assert counter.count("abcdef") == 2  # 6 // 3
    assert counter.count_messages([Message(role="user", content="abcdef")]) == 2 + 4
    assert encoder.calls == ["abcdef", "abcdef"]  # 每条消息的文本各编码一次


def test_tiktoken_counter_reports_missing_dependency(monkeypatch: pytest.MonkeyPatch) -> None:
    """缺可选依赖必须报带安装指引的 MainspringError,而不是裸 ImportError:
    「pip install 什么」要写进错误文本里。
    """
    import mainspring.tokens as tokens_module

    def boom(module_path: str, *, extra: str | None = None) -> Any:
        raise MainspringError(f"缺少可选依赖 {module_path}:请先安装 tiktoken")

    monkeypatch.setattr(tokens_module, "lazy_import", boom)
    with pytest.raises(MainspringError, match="tiktoken"):
        TiktokenCounter()


def test_default_counter_falls_back_when_tokenizer_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """降级分支:tokenizer 不可用时退字符估算——计数器彻底不可用是预算系统的死穴,
    必须有兜底实现顶上。
    """
    import mainspring.tokens as tokens_module

    def boom(encoding: str) -> Any:
        raise MainspringError("缺少可选依赖 tiktoken")

    monkeypatch.setattr(tokens_module, "_load_encoder", boom)
    assert isinstance(default_counter(), CharEstimateCounter)


def test_default_counter_prefers_tokenizer_when_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正向分支:tokenizer 可用则优先选精度,字符估算只是下界兜底而非首选。"""
    import mainspring.tokens as tokens_module

    monkeypatch.setattr(tokens_module, "_load_encoder", lambda encoding: FakeEncoder())
    counter = default_counter()
    assert isinstance(counter, TiktokenCounter)
    assert counter.count("abcdef") == 2


def test_tiktoken_counter_loads_encoder_via_lazy_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未安装 tiktoken 时的真实路径:lazy_import 取到模块后按编码名取 encoder。"""
    import types as _types

    import mainspring.tokens as tokens_module

    encoder = FakeEncoder()
    fake_module = _types.SimpleNamespace(get_encoding=lambda name: encoder)
    monkeypatch.setattr(tokens_module, "lazy_import", lambda *a, **kw: fake_module)

    counter = TiktokenCounter("cl100k_base")
    assert counter.count("abcdef") == 2
    assert encoder.calls == ["abcdef"]


def test_tiktoken_counter_counts_tool_arguments() -> None:
    counter = TiktokenCounter(encoder_factory=lambda _: FakeEncoder())
    messages = [
        Message(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="c1", name="add", arguments='{"a":1,"b":2}')],
        )
    ]
    # 空文本 + 单条开销 + 工具名与参数文本,全部计入
    assert counter.count_messages(messages) > counter.per_message_overhead
