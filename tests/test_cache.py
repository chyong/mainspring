"""T3-8:Prompt Cache——口径归一 / 命中可读 / 组装纪律。

三条验收线各一组用例:

① **命中能从 Usage 读出,且跨厂商可比**:各家把命中数放在不同位置(标准
   `prompt_tokens_details.cached_tokens` / 顶层 `cached_tokens` / DeepSeek
   `prompt_cache_hit_tokens`),更麻烦的是**分母口径不同**——OpenAI 系与 Gemini 的
   `prompt_tokens` 含命中部分,Anthropic 原生就不含。不统一就会让 `budget_tokens`
   把同一批 token 计两遍,命中率也偏低。方言层折减、Usage 定死「input 只记未命中」;
② **Anthropic 断点打点**:`supports_prompt_cache` + `cache_hint` 两个开关都开才打,
   system 尾块与 tools 尾块各一个(两段常量区,各打各的才能各自命中);
③ **组装纪律(常量前置)是真的**:同一 run 内每一步的 system 与 tools 逐字节一致,
   后一步的消息列表以前一步为前缀——缓存能命中不是运气,是这个不变量在守。

「命中」在 CI 里不可能真的发生(没有厂商 key,也没有能落盘的缓存),所以用例一律从
**响应侧**验证:给定一份带命中数的 usage,框架是否如实读出来、折减对不对。
"""

from __future__ import annotations

import itertools
import json
from typing import Any

import httpx
import pytest
from mainspring.agent import Agent
from mainspring.model import ModelProfile, ModelSettings, Provider, TestModel
from mainspring.providers._openai_compat import CACHE_READ_KEYS, OpenAICompatibleModel
from mainspring.providers.anthropic import AnthropicModel
from mainspring.providers.gemini import GeminiModel
from mainspring.runner import Runner
from mainspring.tool import tool
from mainspring.types import Message, ModelResponse, RunEvent, ToolCall, Usage
from pydantic import SecretStr

BASE_URL = "https://api.example.com/v1"
ANTHROPIC_URL = "https://api.anthropic.com"
GEMINI_URL = "https://generativelanguage.googleapis.com"


class ListSink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, event_type: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == event_type]


# ---------------------------------------------------------------- 夹具


def _openai(handler: Any, *, profile: ModelProfile | None = None) -> OpenAICompatibleModel:
    return OpenAICompatibleModel(
        profile=profile
        or ModelProfile(model="test-model", context_window=8192, supports_tools=True),
        provider=Provider(name="openai", base_url=BASE_URL, api_key=SecretStr("sk-test")),
        transport=httpx.MockTransport(handler),
    )


def _openai_body(usage: dict[str, Any]) -> dict[str, Any]:
    return {
        "choices": [{"message": {"role": "assistant", "content": "好"}, "finish_reason": "stop"}],
        "usage": usage,
    }


def _anthropic_model(handler: Any, *, profile: ModelProfile | None = None) -> AnthropicModel:
    return AnthropicModel(
        profile=profile
        or ModelProfile(
            model="claude-test",
            context_window=200000,
            supports_tools=True,
            supports_prompt_cache=True,
        ),
        provider=Provider(
            name="anthropic", base_url=ANTHROPIC_URL, api_key=SecretStr("sk-ant-test")
        ),
        transport=httpx.MockTransport(handler),
    )


def _tool_specs() -> list[Any]:
    @tool
    def add(a: int, b: int) -> int:
        """两数相加。"""
        return a + b

    return [add.spec]


# ------------------------------------------------------- 口径归一(可读性)


async def test_openai_cached_tokens_are_folded_out_of_input_tokens() -> None:
    """标准位置命中:prompt_tokens 含命中数,折减后 input 只记未命中。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_openai_body(
                {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "prompt_tokens_details": {"cached_tokens": 80},
                }
            ),
        )

    response = await _openai(handler).chat([Message(role="user", content="x")], [], ModelSettings())

    assert response.usage.input_tokens == 20  # 100 - 80
    assert response.usage.cache_read_tokens == 80
    # 预算不重复计入:输入侧总计仍是 100(20 未命中 + 80 命中),没有计两遍
    assert response.usage.budget_tokens == 20 + 20 + 80
    assert response.usage.cache_hit_rate == pytest.approx(0.8)


@pytest.mark.parametrize("key", CACHE_READ_KEYS)
async def test_cache_hit_key_variants_are_all_recognized(key: str) -> None:
    """顶层键名:Mosshoit 的 `cached_tokens` 与 DeepSeek 的 `prompt_cache_hit_tokens` 都认。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_openai_body({"prompt_tokens": 60, "completion_tokens": 10, key: 45}),
        )

    usage = (
        await _openai(handler).chat([Message(role="user", content="x")], [], ModelSettings())
    ).usage

    assert usage.cache_read_tokens == 45
    assert usage.input_tokens == 15
    assert usage.cache_hit_rate == pytest.approx(0.75)


async def test_deepseek_reports_hit_and_miss_as_separate_keys() -> None:
    """DeepSeek 把输入拆成 hit + miss:命中数在 `prompt_cache_hit_tokens`。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_openai_body(
                {
                    "prompt_tokens": 2048,
                    "completion_tokens": 64,
                    "prompt_cache_hit_tokens": 1984,
                    "prompt_cache_miss_tokens": 64,
                }
            ),
        )

    usage = (
        await _openai(handler).chat([Message(role="user", content="x")], [], ModelSettings())
    ).usage

    assert usage.cache_read_tokens == 1984
    assert usage.input_tokens == 64  # 与 prompt_cache_miss_tokens 一致
    assert usage.budget_tokens == 2048 + 64


async def test_no_cache_fields_means_zero_hit_not_an_error() -> None:
    """不报缓存的端点(本地 Ollama 等):命中记为 0,输入原样记,不报错。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_openai_body({"prompt_tokens": 30, "completion_tokens": 5}))

    usage = (
        await _openai(handler).chat([Message(role="user", content="x")], [], ModelSettings())
    ).usage

    assert usage == Usage(input_tokens=30, output_tokens=5)
    assert usage.cache_hit_rate == 0.0
    # 空调用的命中率无意义,但不该让统计路径炸掉
    assert Usage().cache_hit_rate == 0.0


async def test_string_encoded_cache_count_is_tolerated() -> None:
    """有些网关把数字序列化成字符串:能认出就认,不认就只能白丢命中数。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_openai_body(
                {"prompt_tokens": 40, "completion_tokens": 5, "prompt_cache_hit_tokens": "30"}
            ),
        )

    usage = (
        await _openai(handler).chat([Message(role="user", content="x")], [], ModelSettings())
    ).usage

    assert usage.cache_read_tokens == 30
    assert usage.input_tokens == 10


@pytest.mark.parametrize(
    ("prompt_tokens", "cache_read", "expected_input", "expected_read"),
    [
        (100, 120, 0, 100),  # 命中数大于总量:按「全命中」封顶,不让预算虚增
        (-5, 10, 0, 0),  # 负数总量:一律夹到 0
        (100, -3, 100, 0),  # 负数命中:当作没命中
        (0, 0, 0, 0),  # 全 0:命中率走零分支
    ],
)
def test_dirty_vendor_numbers_are_clamped(
    prompt_tokens: int, cache_read: int, expected_input: int, expected_read: int
) -> None:
    """厂商回传脏数据时宁可少记缓存,也不能让预算算错(错误预算比错误命中率更疼)。"""
    usage = Usage.from_prompt_total(prompt_tokens=prompt_tokens, cache_read_tokens=cache_read)

    assert usage.input_tokens == expected_input
    assert usage.cache_read_tokens == expected_read


async def test_gemini_cached_content_is_folded_out_of_prompt_tokens() -> None:
    """Gemini 官方口径明确「cached tokens are part of the prompt total」,同样要折减。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "好"}]}, "finishReason": "STOP"}],
                "usageMetadata": {
                    "promptTokenCount": 500,
                    "candidatesTokenCount": 30,
                    "cachedContentTokenCount": 460,
                    "thoughtsTokenCount": 12,
                },
            },
        )

    model = GeminiModel(
        profile=ModelProfile(model="gemini-test", context_window=1000000, supports_tools=True),
        provider=Provider(name="gemini", base_url=GEMINI_URL, api_key=SecretStr("k")),
        transport=httpx.MockTransport(handler),
    )
    usage = (await model.chat([Message(role="user", content="x")], [], ModelSettings())).usage

    assert usage.input_tokens == 40
    assert usage.cache_read_tokens == 460
    assert usage.reasoning_tokens == 12
    assert usage.cache_hit_rate == pytest.approx(0.92)


# ---------------------------------------------------------- Anthropic 打点


async def _anthropic_payload(
    handler_sink: list[dict[str, Any]],
    *,
    profile: ModelProfile | None = None,
    settings: ModelSettings | None = None,
) -> dict[str, Any]:
    def handler(request: httpx.Request) -> httpx.Response:
        handler_sink.append(json.loads(request.content))
        return httpx.Response(
            200, json={"content": [{"type": "text", "text": "好"}], "stop_reason": "end_turn"}
        )

    await _anthropic_model(handler, profile=profile).chat(
        [Message(role="system", content="你是助手"), Message(role="user", content="在吗")],
        _tool_specs(),
        settings or ModelSettings(),
    )
    return handler_sink[-1]


async def test_anthropic_marks_both_constant_regions() -> None:
    """system 与 tools 是两段常量区:尾块各打一个断点,才各自能命中。"""
    payload = await _anthropic_payload([])

    assert payload["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert payload["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    # 断点不能顺手打到 messages 上:那是易变区,打了反而挤占 4 个断点额度
    assert all("cache_control" not in block for block in _blocks(payload["messages"]))


async def test_anthropic_skips_marks_when_cache_hint_is_off() -> None:
    """单次调用可以关掉缓存提示:关了就是完全不打断点,而不是打错位置。"""
    payload = await _anthropic_payload([], settings=ModelSettings(cache_hint=False))

    assert "cache_control" not in json.dumps(payload)


async def test_anthropic_skips_marks_when_profile_denies_cache() -> None:
    """Profile 没声明缓存能力就不打点:能力标志驱动降级,不靠运行时撞错。"""
    payload = await _anthropic_payload(
        [],
        profile=ModelProfile(model="claude-test", context_window=200000, supports_tools=True),
    )

    assert "cache_control" not in json.dumps(payload)


def _blocks(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        block
        for message in messages
        if isinstance(message.get("content"), list)
        for block in message["content"]
        if isinstance(block, dict)
    ]


async def test_anthropic_cache_usage_is_readable_from_usage() -> None:
    """写入与命中分成两栏上报,命中率只看命中那一栏。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": "好"}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 40,
                    "output_tokens": 10,
                    "cache_creation_input_tokens": 960,
                    "cache_read_input_tokens": 4000,
                },
            },
        )

    usage = (
        await _anthropic_model(handler).chat(
            [Message(role="user", content="x")], [], ModelSettings()
        )
    ).usage

    # Anthropic 原生input_tokens 就不含缓存,这里不折减(与 OpenAI 系的差异所在)
    assert usage.input_tokens == 40
    assert usage.cache_creation_tokens == 960
    assert usage.cache_read_tokens == 4000
    assert usage.cache_hit_rate == pytest.approx(4000 / 5000)
    assert usage.budget_tokens == 5010


# ------------------------------------------------------------ 组装纪律


def _assistant_call(call_id: str) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id=call_id, name="add", arguments='{"a":1,"b":2}')],
        ),
        usage=Usage(input_tokens=10, output_tokens=5),
        finish_reason="tool_calls",
    )


@tool
def add(a: int, b: int) -> int:
    """两数相加。"""
    return a + b


async def test_constant_prefix_stays_byte_identical_across_steps() -> None:
    """常量前置:同一 run 内每步的 system 与 tools 逐字节一致,消息只向后追加。

    这条不变量才是缓存能命中的前提。任何「顺手把时间戳塞进 system」「按需重排工具」
    都会让前缀漂移,命中率归零且没有任何报错——所以用用例钉住。
    """
    model = TestModel([_assistant_call("c1"), _assistant_call("c2"), "好了"])
    agent = Agent(
        name="cache-discipline",
        model=model,
        instructions="你是助手,只回答确定的事。",
        tools=[add],
    )
    result = await Runner(sink=ListSink()).run(agent, "开始")
    assert result.finish_reason == "stop"

    calls = model.calls
    assert len(calls) == 3
    systems = [call.messages[0] for call in calls]
    assert {message.role for message in systems} == {"system"}
    assert {message.text_content() for message in systems} == {"你是助手,只回答确定的事。"}
    tool_lists = [json.dumps([spec.model_dump() for spec in call.tools]) for call in calls]
    assert len(set(tool_lists)) == 1

    # 后一步的消息列表以前一步为前缀(允许上下文压缩改写,但本用例远未到阈值)
    for previous, current in itertools.pairwise(calls):
        assert current.messages[: len(previous.messages)] == previous.messages


async def test_wire_payload_keeps_system_first_and_tools_stable() -> None:
    """走到线上也一样:system 恒在 messages[0],tools 顺序不重排。"""
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        if len(bodies) < 3:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"c{len(bodies)}",
                                        "type": "function",
                                        "function": {"name": "add", "arguments": '{"a":1,"b":2}'},
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 5},
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "好了"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 200, "completion_tokens": 5},
            },
        )

    agent = Agent(
        name="wire-discipline",
        model=_openai(
            handler,
            profile=ModelProfile(model="test-model", context_window=8192, supports_tools=True),
        ),
        instructions="你是助手。",
        tools=[add],
    )
    await Runner(sink=ListSink()).run(agent, "开始")

    assert len(bodies) == 3
    first = bodies[0]
    assert first["messages"][0]["role"] == "system"
    for body in bodies:
        assert body["messages"][0] == first["messages"][0]
        assert body["tools"] == first["tools"]
    for previous, current in itertools.pairwise(bodies):
        assert current["messages"][: len(previous["messages"])] == previous["messages"]
