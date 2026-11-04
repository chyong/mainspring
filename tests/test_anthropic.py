"""T3-1:Anthropic 原生方言——出站映射 / 入站映射 / SSE 流 / 错误分类 / thinking 参数。

守护的契约:框架 Message 模型与 Messages API wire 格式互转不丢信息也不添乱——
system 提升为独立块数组、assistant 块按 thinking → text → tool_use 规范序(§2.1)、
tool 结果按「角色交替」硬规则合并进 user 消息。thinking_signature 是思考链的防篡改
凭证:无签名的一律不出站,有签名的原样回传;这条与缓存打点一样没有商量余地。

错误侧:HTTP 状态码与 error.type 双通道归一到统一 error_type 词表(重试 / 降级只认
这个词表),归类不出的落 unknown 而不是乱猜;流式侧坏帧必须显式报 invalid_response,
keepalive / 未知事件等噪声帧静默跳过——能容忍的忍,不能容忍的响。
"""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from mainspring.config import ModelConfig, build_model
from mainspring.errors import MainspringError, ModelAPIError
from mainspring.model import (
    ModelProfile,
    ModelSettings,
    Provider,
    RetryPolicy,
    StreamAggregator,
)
from mainspring.providers.anthropic import ANTHROPIC_VERSION, AnthropicModel, create_model
from mainspring.types import ImagePart, Message, TextPart, ToolCall, ToolSpec
from pydantic import SecretStr

BASE_URL = "https://api.anthropic.com"
Handler = Callable[[httpx.Request], httpx.Response]


def _profile(**overrides: Any) -> ModelProfile:
    base: dict[str, Any] = {
        "model": "claude-test",
        "context_window": 200000,
        "supports_tools": True,
        "supports_vision": True,
        "supports_prompt_cache": True,
    }
    base.update(overrides)
    return ModelProfile(**base)


def _model(
    handler: Handler,
    *,
    profile: ModelProfile | None = None,
    provider: Provider | None = None,
) -> AnthropicModel:
    return AnthropicModel(
        profile=profile or _profile(),
        provider=provider
        or Provider(name="anthropic", base_url=BASE_URL, api_key=SecretStr("sk-ant-test")),
        transport=httpx.MockTransport(handler),
    )


def _json_response(payload: dict[str, Any], status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, content=json.dumps(payload).encode())


def _sse(*frames: tuple[str, dict[str, Any]]) -> bytes:
    lines: list[str] = []
    for name, data in frames:
        lines.extend([f"event: {name}", f"data: {json.dumps(data)}", ""])
    return "\n".join(lines).encode()


def _text_response(text: str, *, stop_reason: str = "end_turn") -> httpx.Response:
    return _json_response(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
            "stop_reason": stop_reason,
            "usage": {"input_tokens": 10, "output_tokens": 3},
        }
    )


TOOLS = [ToolSpec(name="add", description="相加", parameters={"type": "object"})]


# ---------------------------------------------------------------- 出站映射


async def test_system_is_lifted_to_blocks_and_cache_control_marked() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        captured["headers"] = dict(request.headers)
        captured["url"] = str(request.url)
        return _text_response("好的")

    model = _model(handler)
    response = await model.chat(
        [
            Message(role="system", content="你是严谨的助手"),
            Message(role="user", content="你好"),
        ],
        TOOLS,
        ModelSettings(max_output_tokens=256),
    )

    body = captured["body"]
    # system 从 messages 里提出来单独成块数组,尾块打 cache_control(前缀缓存断点)
    assert body["system"] == [
        {"type": "text", "text": "你是严谨的助手", "cache_control": {"type": "ephemeral"}}
    ]
    assert [message["role"] for message in body["messages"]] == ["user"]
    assert body["messages"][0]["content"] == [{"type": "text", "text": "你好"}]
    # tools 用 input_schema 且尾块同样打点(tools 与 system 是两段常量区)
    assert body["tools"][0]["input_schema"] == {"type": "object"}
    assert body["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert body["max_tokens"] == 256
    assert body["stream"] is False
    # 鉴权走 x-api-key + anthropic-version,不是 Bearer
    assert captured["headers"]["x-api-key"] == "sk-ant-test"
    assert captured["headers"]["anthropic-version"] == ANTHROPIC_VERSION
    assert "authorization" not in captured["headers"]
    assert captured["url"] == f"{BASE_URL}/v1/messages"
    assert response.message.text_content() == "好的"
    assert response.usage.input_tokens == 10


async def test_cache_control_off_when_profile_or_setting_disables_it() -> None:
    """两个开关 AND 语义:profile 能力位与单次 cache_hint 任一关掉就完全不打点。"""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return _text_response("ok")

    await _model(handler, profile=_profile(supports_prompt_cache=False)).chat(
        [Message(role="system", content="sys"), Message(role="user", content="hi")],
        [],
        ModelSettings(),
    )
    assert "cache_control" not in captured["body"]["system"][-1]

    await _model(handler).chat(
        [Message(role="system", content="sys"), Message(role="user", content="hi")],
        [],
        ModelSettings(cache_hint=False),
    )
    assert "cache_control" not in captured["body"]["system"][-1]


async def test_assistant_blocks_follow_canonical_order_and_merge_tool_results() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return _text_response("收工")

    model = _model(handler)
    await model.chat(
        [
            Message(role="user", content="并行两个调用"),
            Message(
                role="assistant",
                content="我来算",
                thinking="先想一下",
                thinking_signature="sig-abc",
                tool_calls=[
                    ToolCall(id="c1", name="add", arguments='{"a": 1, "b": 2}'),
                    ToolCall(id="c2", name="add", arguments="not-json"),
                    ToolCall(id="c3", name="add", arguments="[1, 2]"),
                ],
            ),
            Message(role="tool", content="3", tool_call_id="c1"),
            Message(role="tool", content="参数非法", tool_call_id="c2", tool_is_error=True),
            Message(role="user", content="继续"),
        ],
        TOOLS,
        ModelSettings(),
    )

    messages = captured["body"]["messages"]
    # 规范序:thinking → text → tool_use(§2.1),签名随块原样回传
    assistant = messages[1]
    assert assistant["role"] == "assistant"
    assert [block["type"] for block in assistant["content"]] == [
        "thinking",
        "text",
        "tool_use",
        "tool_use",
        "tool_use",
    ]
    assert assistant["content"][0] == {
        "type": "thinking",
        "thinking": "先想一下",
        "signature": "sig-abc",
    }
    # input 是对象:合法 JSON 原样解析,非法 / 非对象一律空对象(参数错误已由工具层回填)
    assert assistant["content"][2]["input"] == {"a": 1, "b": 2}
    assert assistant["content"][3]["input"] == {}
    assert assistant["content"][4]["input"] == {}
    # 连续两条 tool + 紧跟的 user 合并成同一条 user 消息(Anthropic 要求角色交替)
    assert [message["role"] for message in messages] == ["user", "assistant", "user"]
    tail = messages[2]["content"]
    assert [block["type"] for block in tail] == ["tool_result", "tool_result", "text"]
    assert tail[0]["tool_use_id"] == "c1"
    assert "is_error" not in tail[0]
    assert tail[1]["is_error"] is True


async def test_unsigned_thinking_never_leaves_and_empty_message_is_skipped() -> None:
    """无签名 thinking 不出站(严格端点会 400),空 content 的 assistant 整条丢弃。"""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return _text_response("ok")

    model = _model(handler)
    await model.chat(
        [
            Message(role="user", content="问"),
            Message(role="assistant", thinking="无签名的思考", content="答"),
            Message(role="assistant", content=""),  # 空消息出站会被严格端点拒绝
        ],
        [],
        ModelSettings(),
    )
    messages = captured["body"]["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant"]
    assert [block["type"] for block in messages[1]["content"]] == ["text"]


async def test_image_parts_map_to_base64_and_url_sources() -> None:
    """ImagePart 两种来源各自映射:base64 进 source.data,URL 进 source.url。"""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return _text_response("看到了")

    content = [
        TextPart(text="这是什么"),
        ImagePart(data="QUJD", media_type="image/png"),
        ImagePart(url="https://example.com/a.png"),
    ]
    await _model(handler).chat([Message(role="user", content=content)], [], ModelSettings())

    blocks = captured["body"]["messages"][0]["content"]
    assert blocks[1] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"},
    }
    assert blocks[2] == {
        "type": "image",
        "source": {"type": "url", "url": "https://example.com/a.png"},
    }


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("auto", {"type": "auto"}),
        ("none", {"type": "none"}),
        ("required", {"type": "any"}),
        ("add", {"type": "tool", "name": "add"}),
    ],
)
async def test_tool_choice_mapping(raw: Any, expected: dict[str, Any]) -> None:
    """tool_choice 词表逐值映射:auto / none 原样,required 折成 any,add 折成 tool+name。"""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return _text_response("ok")

    await _model(handler).chat(
        [Message(role="user", content="x")], TOOLS, ModelSettings(tool_choice=raw)
    )
    assert captured["body"]["tool_choice"] == expected


# ---------------------------------------------------------------- 入站映射


async def test_response_maps_thinking_tool_use_usage_and_stop_reason() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "先看订单", "signature": "sig-1"},
                    "非块元素按跳过处理",
                    {"type": "text", "text": "我来查"},
                    {"type": "tool_use", "id": "t1", "name": "add", "input": {"a": 1}},
                    {"type": "tool_use", "name": "add", "input": "非对象"},
                    {"type": "redacted_thinking", "data": "xxx"},
                ],
                "stop_reason": "tool_use",
                "usage": {
                    "input_tokens": 12,
                    "output_tokens": 30,
                    "cache_creation_input_tokens": 100,
                    "cache_read_input_tokens": 200,
                },
            }
        )

    response = await _model(handler).chat(
        [Message(role="user", content="查订单")], TOOLS, ModelSettings()
    )

    message = response.message
    assert message.thinking == "先看订单"
    assert message.thinking_signature == "sig-1"
    assert message.text_content() == "我来查"
    assert [call.name for call in message.tool_calls] == ["add", "add"]
    assert message.tool_calls[0].arguments == '{"a": 1}'
    assert message.tool_calls[1].arguments == "{}"
    assert message.tool_calls[1].id.startswith("call_")  # 缺 id 时补生成
    assert response.finish_reason == "tool_calls"
    # 四字段用量:缓存两项供 T3-8 读命中率
    assert response.usage.cache_creation_tokens == 100
    assert response.usage.cache_read_tokens == 200
    assert response.usage.budget_tokens == 12 + 30 + 100 + 200


async def test_thinking_block_without_signature_and_odd_usage_values() -> None:
    """脏数据容错:无签名块照常取 thinking;字符串 / null 的 usage 归零而不是炸。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            {
                "content": [
                    {"type": "thinking", "thinking": "想一想"},
                    {"type": "text", "text": "答"},
                ],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": "many", "output_tokens": None},
            }
        )

    response = await _model(handler).chat([Message(role="user", content="问")], [], ModelSettings())
    assert response.message.thinking == "想一想"
    assert response.message.thinking_signature is None
    assert response.usage.input_tokens == 0 and response.usage.output_tokens == 0


@pytest.mark.parametrize(
    ("stop_reason", "expected"),
    [
        ("end_turn", "stop"),
        ("stop_sequence", "stop"),
        ("pause_turn", "stop"),
        ("max_tokens", "length"),
        ("refusal", "content_filter"),
        ("weird_new_reason", "stop"),
    ],
)
async def test_stop_reason_maps_to_model_level_vocabulary(stop_reason: str, expected: str) -> None:
    """厂商新增 stop_reason 兜底为 stop:失去精确分类可以接受,抛异常不可接受。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            {"content": [{"type": "text", "text": "x"}], "stop_reason": stop_reason}
        )

    response = await _model(handler).chat([Message(role="user", content="x")], [], ModelSettings())
    assert response.finish_reason == expected


# ---------------------------------------------------------------- 流式


async def test_stream_aggregates_thinking_signature_text_and_tool_arguments() -> None:
    body = _sse(
        (
            "message_start",
            {
                "type": "message_start",
                "message": {"usage": {"input_tokens": 12, "cache_read_input_tokens": 8}},
            },
        ),
        (
            "content_block_start",
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "先想"},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "sig-stream"},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "我来"},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "算"},
            },
        ),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "tool_use", "id": "t1", "name": "add"},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": '{"a": '},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": "1}"},
            },
        ),
        ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": "非对象分片"}),
        ("content_block_stop", {"type": "content_block_stop", "index": 1}),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 5},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    aggregator = StreamAggregator()
    async for event in _model(handler).stream(
        [Message(role="user", content="算一下")], TOOLS, ModelSettings()
    ):
        aggregator.feed(event)
    result = aggregator.result()

    assert result.message.thinking == "先想"
    assert result.message.thinking_signature == "sig-stream"
    assert result.message.text_content() == "我来算"
    assert result.message.tool_calls[0].id == "t1"
    assert result.message.tool_calls[0].arguments == '{"a": 1}'
    assert result.finish_reason == "tool_calls"
    # 分帧用量累加:message_start 的输入 + message_delta 的输出
    assert result.usage.input_tokens == 12
    assert result.usage.output_tokens == 5
    assert result.usage.cache_read_tokens == 8


async def test_stream_error_frame_and_odd_control_frames() -> None:
    def error_handler(request: httpx.Request) -> httpx.Response:
        body = _sse(
            ("error", {"type": "error", "error": {"type": "overloaded_error", "message": "过载"}})
        )
        return httpx.Response(200, content=body)

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(error_handler).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        ):
            pass
    assert excinfo.value.error_type == "server_error"
    assert "过载" in str(excinfo.value)

    def odd_handler(request: httpx.Request) -> httpx.Response:
        # keepalive / 未知事件 / 缺字段的 message_delta / 非 dict 的 usage 一律不炸
        lines = [
            ": ping",
            "id: 42",
            "event: ping",
            'data: {"type": "ping"}',
            "event: message_delta",
            'data: {"type": "message_delta", "delta": {}}',
            "event: message_start",
            'data: {"type": "message_start", "message": {"usage": "oops"}}',
            "event: content_block_delta",
            'data: {"type": "content_block_delta", "index": 0, "delta": {"type": "unknown_delta"}}',
        ]
        return httpx.Response(200, content="\n".join(lines).encode())

    events = [
        event
        async for event in _model(odd_handler).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        )
    ]
    assert events == []


@pytest.mark.parametrize("frame", ["data: not-json", "data: [1, 2]"])
async def test_stream_bad_frame_raises_invalid_response(frame: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=frame.encode())

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(handler).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        ):
            pass
    assert excinfo.value.error_type == "invalid_response"


async def test_unknown_stop_reason_with_tool_use_infers_tool_calls() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            {
                "content": [{"type": "tool_use", "id": "t1", "name": "add", "input": {}}],
                "stop_reason": "brand_new_reason",
            }
        )

    response = await _model(handler).chat(
        [Message(role="user", content="x")], TOOLS, ModelSettings()
    )
    assert response.finish_reason == "tool_calls"


async def test_stream_error_frame_without_structured_error_payload() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_sse(("error", {"type": "error", "error": "boom"})))

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(handler).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        ):
            pass
    assert excinfo.value.error_type == "server_error"


async def test_stream_http_error_timeout_and_network() -> None:
    def http_429(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            content=json.dumps(
                {"error": {"type": "rate_limit_error", "message": "太快了"}}
            ).encode(),
        )

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(http_429).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        ):
            pass
    assert excinfo.value.error_type == "rate_limit"
    assert "太快了" in str(excinfo.value)

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(timeout).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        ):
            pass
    assert excinfo.value.error_type == "timeout"

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connect failed", request=request)

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(broken).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        ):
            pass
    assert excinfo.value.error_type == "server_error"


# ---------------------------------------------------------------- 错误与重试


async def test_chat_retries_then_reports_attempts() -> None:
    """429 一次后成功:attempts 记录真实调用次数,供观测与成本核对。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, content=b'{"error": {"type": "rate_limit_error"}}')
        return _text_response("第二次成功")

    response = await _model(handler).chat(
        [Message(role="user", content="x")],
        [],
        ModelSettings(retry=RetryPolicy(max_attempts=3, initial_backoff=0)),
    )
    assert response.attempts == 2
    assert response.message.text_content() == "第二次成功"


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (401, b'{"error": {"type": "authentication_error"}}', "auth_error"),
        (401, b"plain denied", "auth_error"),  # 错误体无分类标签时按状态码兜底
        (429, b"slow down", "rate_limit"),
        (
            400,
            '{"error": {"type": "invalid_request_error", "message": "长度超限"}}'.encode(),
            "invalid_request",
        ),
        (529, b'{"error": {"type": "overloaded_error"}}', "server_error"),
        (402, b"plain text body", "unknown"),
        (404, b'{"unexpected": true}', "invalid_request"),
        (500, b"", "server_error"),
    ],
)
async def test_http_error_classification(status: int, body: bytes, expected: str) -> None:
    """分类只看状态码 + error.type:无标签的体按状态码兜底,402 / 空体落 unknown。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=body)

    with pytest.raises(ModelAPIError) as excinfo:
        await _model(handler).chat(
            [Message(role="user", content="x")],
            [],
            ModelSettings(retry=RetryPolicy(max_attempts=1)),
        )
    assert excinfo.value.error_type == expected
    assert excinfo.value.status_code == status


async def test_chat_timeout_network_and_bad_payload() -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    with pytest.raises(ModelAPIError) as excinfo:
        await _model(timeout).chat([Message(role="user", content="x")], [], ModelSettings())
    assert excinfo.value.error_type == "timeout"

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    with pytest.raises(ModelAPIError) as excinfo:
        await _model(broken).chat([Message(role="user", content="x")], [], ModelSettings())
    assert excinfo.value.error_type == "server_error"

    for payload in (b"not-json", b"[1, 2]", b'{"content": "not-a-list"}'):
        with pytest.raises(ModelAPIError) as excinfo:
            await _model(lambda request, p=payload: httpx.Response(200, content=p)).chat(
                [Message(role="user", content="x")], [], ModelSettings()
            )
        assert excinfo.value.error_type == "invalid_response"


async def test_missing_base_url_is_mainspring_error() -> None:
    """缺 base_url 是装配缺陷:报 MainspringError,不进 ModelAPIError 的重试 / 降级通道。"""
    model = _model(lambda request: _text_response("x"), provider=Provider(name="anthropic"))
    with pytest.raises(MainspringError):
        await model.chat([Message(role="user", content="x")], [], ModelSettings())


# ---------------------------------------------------------------- thinking 参数


async def test_thinking_budget_respects_profile_and_max_tokens_constraint() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return _text_response("ok")

    # Profile 未声明 reasoning → 不开 thinking(降级而非撞 400)
    await _model(handler).chat(
        [Message(role="user", content="x")], [], ModelSettings(reasoning_effort="high")
    )
    assert "thinking" not in captured["body"]

    # 声明 reasoning 且 max_tokens 小于 budget → 抬到 budget + 1024(Anthropic 硬约束)
    await _model(handler, profile=_profile(supports_reasoning=True)).chat(
        [Message(role="user", content="x")],
        [],
        ModelSettings(reasoning_effort="high", max_output_tokens=1000),
    )
    assert captured["body"]["thinking"] == {"type": "enabled", "budget_tokens": 8192}
    assert captured["body"]["max_tokens"] == 8192 + 1024

    # max_tokens 充足时按原值走三层优先级
    await _model(handler, profile=_profile(supports_reasoning=True)).chat(
        [Message(role="user", content="x")],
        [],
        ModelSettings(reasoning_effort="minimal", max_output_tokens=16000),
    )
    assert captured["body"]["max_tokens"] == 16000


async def test_max_tokens_falls_back_to_default_when_unset() -> None:
    """max_output_tokens 未设时下发端点默认 4096:请求必须有界,避免厂商侧无上限计费。"""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return _text_response("ok")

    await _model(handler).chat([Message(role="user", content="x")], [], ModelSettings())
    assert captured["body"]["max_tokens"] == 4096


# ---------------------------------------------------------------- 装配


def test_create_model_reads_key_from_env_and_gateway_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-from-env")
    model = create_model("claude-test")
    assert model.provider.api_key is not None
    assert model.provider.api_key.get_secret_value() == "sk-from-env"
    assert model.provider.base_url == BASE_URL
    assert model.profile.supports_tools is True


async def test_gateway_provider_only_changes_endpoint_and_headers() -> None:
    """Bedrock / Vertex 前置网关:同一方言,只换 base_url + 鉴权头 + 版本号。"""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        return _text_response("网关回答")

    gateway = Provider(
        name="bedrock-gateway",
        base_url="https://gateway.internal/bedrock",
        api_key=SecretStr("gw-token"),
        api_version="2023-01-01",
        extra={"anthropic_beta": "prompt-caching-2024-07-31"},
    )
    settings = ModelSettings(extra_headers={"x-amz-signature": "sig"})
    response = await _model(handler, provider=gateway).chat(
        [Message(role="user", content="x")], [], settings
    )

    assert response.message.text_content() == "网关回答"
    assert captured["url"] == "https://gateway.internal/bedrock/v1/messages"
    assert captured["headers"]["x-amz-signature"] == "sig"
    assert captured["headers"]["anthropic-version"] == "2023-01-01"


def test_config_layer_builds_anthropic_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-config")
    model = build_model(ModelConfig(provider="anthropic", model="claude-test"))
    assert isinstance(model, AnthropicModel)
    assert model.profile.model == "claude-test"
