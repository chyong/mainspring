"""T1-4:OpenAI 兼容方言基类——非流式 / SSE / 边界 / reasoning 映射。

这是覆盖面最大的方言:openai / deepseek / qwen / moonshot / glm / ollama 全走这一层,
薄配置只差端点与画像。四条验收面:

① **出站映射**:多模态部件、tool 角色、strict 工具参数照转;thinking /
   reasoning_content 不回传——推理痕迹只进不出的单向语义;
② **入站映射**:reasoning 字段按映射表认各家写法、缺 id 的 tool_call 补生成且同批
   唯一、usage 按 T3-8 口径折减(input 只记未命中);
③ **流式**:噪声帧(注释 / 空行 / 畸形 choices)容忍,坏帧报 invalid_response,
   usage 帧与 [DONE] 各归各位;
④ **错误与重试**:三类故障(网络 / HTTP / 超时)映射进 error_type 词表,401 不重试,
   chat 耗尽后收口为不可重试错误交上层降级(ADR-003 依赖该口径)。
"""

import json
from collections.abc import Callable

import httpx
import pytest
from mainspring.errors import MainspringError, ModelAPIError
from mainspring.model import (
    ModelProfile,
    ModelSettings,
    Provider,
    RetryPolicy,
    StreamAggregator,
    StreamEvent,
)
from mainspring.providers._openai_compat import REASONING_CONTENT_KEYS, OpenAICompatibleModel
from mainspring.providers.ollama import create_model as create_ollama
from mainspring.types import ImagePart, Message, TextPart, ToolCall, ToolSpec, Usage
from pydantic import SecretStr

BASE_URL = "https://api.example.com/v1"

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.mark.asyncio
async def test_stream_ignores_sse_control_lines_and_odd_frames() -> None:
    """噪声帧清单逐项过:注释行、空行、非字典 choice、tool_calls 里的 null 都只跳不炸。"""
    lines = [
        "event: message",
        "",
        _sse({"choices": [{"delta": {"content": "x"}, "finish_reason": None}]}),
        "id: 42",
        _sse({"choices": [None, {"delta": ["not-dict"]}]}),
        _sse({"choices": [{"delta": {"tool_calls": [None, {"index": 0, "id": "c1"}]}}]}),
        "data: [DONE]",
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content="\n".join(lines).encode())

    aggregator = StreamAggregator()
    async for event in _model(handler).stream(
        [Message(role="user", content="x")], [], ModelSettings()
    ):
        aggregator.feed(event)
    assert aggregator.result().message.content == "x"


@pytest.mark.asyncio
async def test_stream_non_dict_frame_raises_invalid_response() -> None:
    """帧是 JSON 但不是对象(如数字)同样无效:后续解析假定 dict,破前提必须早失败。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"data: 123\n\ndata: [DONE]\n\n")

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(handler).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        ):
            pass
    assert excinfo.value.error_type == "invalid_response"


@pytest.mark.asyncio
async def test_chat_network_error_and_response_without_message_or_usage() -> None:
    """三类边界:网络断归 server_error;缺 message 报错;分段 content 只取 text 段。"""

    def broken_network(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connect failed", request=request)

    settings = ModelSettings(retry=RetryPolicy(max_attempts=1))
    with pytest.raises(ModelAPIError) as excinfo:
        await _model(broken_network).chat([Message(role="user", content="x")], [], settings)
    assert excinfo.value.error_type == "server_error"

    def no_message(request: httpx.Request) -> httpx.Response:
        return _response({"choices": [{"finish_reason": "stop"}], "usage": "oops"})

    with pytest.raises(ModelAPIError) as excinfo:
        await _model(no_message).chat([Message(role="user", content="x")], [], ModelSettings())
    assert "message" in str(excinfo.value)

    def text_parts_content(request: httpx.Request) -> httpx.Response:
        return _response(
            {
                "choices": [
                    {
                        "message": {"content": [{"type": "text", "text": "分段"}, {"type": "x"}]},
                        "finish_reason": "stop",
                    }
                ]
            }
        )

    response = await _model(text_parts_content).chat(
        [Message(role="user", content="x")], [], ModelSettings()
    )
    assert response.message.content == "分段"
    assert response.usage == Usage()


@pytest.mark.parametrize(
    "module_name,provider,model,expected_url",
    [
        ("openai", "openai", "gpt-4o-mini", "https://api.openai.com/v1/chat/completions"),
        ("deepseek", "deepseek", "deepseek-chat", "https://api.deepseek.com/v1/chat/completions"),
        (
            "qwen",
            "qwen",
            "qwen-plus",
            "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        ),
        (
            "moonshot",
            "moonshot",
            "moonshot-v1-8k",
            "https://api.moonshot.cn/v1/chat/completions",
        ),
        ("glm", "glm", "glm-4-flash", "https://open.bigmodel.cn/api/paas/v4/chat/completions"),
    ],
)
def test_thin_vendor_configs_only_differ_by_endpoint(
    module_name: str, provider: str, model: str, expected_url: str
) -> None:
    """薄配置收敛验证:五个厂商同一基类,只差端点 / 默认模型 / 能力画像。"""
    import asyncio
    import importlib

    module = importlib.import_module(f"mainspring.providers.{module_name}")
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return _response(
            {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}
        )

    instance = module.create_model(model, api_key="sk-test", transport=httpx.MockTransport(handler))
    assert instance.provider.name == provider
    assert instance.profile.model == model
    asyncio.run(instance.chat([Message(role="user", content="x")], [], ModelSettings()))
    assert seen["url"] == expected_url


def _sse(payload: dict[str, object]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}"


def _model(
    handler: Handler,
    *,
    settings: ModelSettings | None = None,
    profile: ModelProfile | None = None,
    provider: Provider | None = None,
) -> OpenAICompatibleModel:
    return OpenAICompatibleModel(
        profile=profile
        or ModelProfile(model="test-model", context_window=8192, supports_tools=True),
        provider=provider
        or Provider(name="openai", base_url=BASE_URL, api_key=SecretStr("sk-test")),
        settings=settings,
        transport=httpx.MockTransport(handler),
    )


def _response(payload: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json=payload)


def _tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="get_weather",
            description="查询天气",
            parameters={"type": "object", "properties": {"city": {"type": "string"}}},
            strict=True,
        )
    ]


@pytest.mark.asyncio
async def test_chat_non_stream_parses_message_reasoning_usage_and_missing_call_id() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return _response(
            {
                "choices": [
                    {
                        "message": {
                            "content": "好的",
                            "reasoning_content": "先想一下",
                            "tool_calls": [
                                {
                                    "type": "function",
                                    "function": {
                                        "name": "get_weather",
                                        "arguments": '{"city":"上海"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {
                    "prompt_tokens": 12,
                    "completion_tokens": 9,
                    "prompt_tokens_details": {"cached_tokens": 4},
                    "completion_tokens_details": {"reasoning_tokens": 3},
                },
            }
        )

    model = _model(handler)
    response = await model.chat(
        [Message(role="user", content="天气怎么样")],
        _tools(),
        ModelSettings(temperature=0.3, max_output_tokens=256, seed=7),
    )

    assert captured["url"] == f"{BASE_URL}/chat/completions"
    assert captured["auth"] == "Bearer sk-test"
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["model"] == "test-model"
    assert body["stream"] is False
    assert body["temperature"] == 0.3
    assert body["max_tokens"] == 256
    assert body["seed"] == 7
    assert body["tools"][0]["function"]["strict"] is True

    assert response.message.content == "好的"
    assert response.message.thinking == "先想一下"
    assert response.finish_reason == "tool_calls"
    call = response.message.tool_calls[0]
    assert call.id  # 缺失 id 由 adapter 补生成
    assert call.name == "get_weather"
    assert call.arguments == '{"city":"上海"}'
    # input_tokens=8 而非 12:T3-8 口径归一——prompt_tokens(12)含命中缓存的 4,
    # Usage.input_tokens 只记「未命中」的部分,否则 budget_tokens 会把 4 计两遍
    assert response.usage == Usage(
        input_tokens=8,
        output_tokens=9,
        cache_read_tokens=4,
        reasoning_tokens=3,
    )
    assert response.usage.cache_hit_rate == pytest.approx(4 / 12)


@pytest.mark.asyncio
async def test_chat_missing_call_ids_are_unique() -> None:
    """同批多个缺 id 的 tool_call 各自补且互不相同:回填靠 id 对齐,重 id 会串结果。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return _response(
            {
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {"function": {"name": "a", "arguments": "{}"}},
                                {"function": {"name": "b", "arguments": "{}"}},
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {},
            }
        )

    response = await _model(handler).chat([Message(role="user", content="x")], [], ModelSettings())
    ids = [call.id for call in response.message.tool_calls]
    assert all(ids) and len(set(ids)) == 2


@pytest.mark.asyncio
async def test_outbound_messages_convert_multimodal_tool_role_and_drop_thinking() -> None:
    """thinking 单向语义:入站可收、出站必丢——推理痕迹不得在多轮间回灌给端点。"""
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return _response(
            {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}
        )

    messages = [
        Message(role="system", content="你是助手"),
        Message(
            role="user",
            content=[
                TextPart(text="看图"),
                ImagePart(url="https://example.com/a.png"),
                ImagePart(data="aGVsbG8=", media_type="image/png"),
            ],
        ),
        Message(
            role="assistant",
            content="",
            thinking="不该回传",
            tool_calls=[ToolCall(id="call_1", name="get_weather", arguments="{}")],
        ),
        Message(role="tool", content="晴", tool_call_id="call_1"),
    ]
    await _model(handler).chat(messages, _tools(), ModelSettings())

    body = captured["body"]
    assert isinstance(body, dict)
    sent = body["messages"]
    assert sent[0] == {"role": "system", "content": "你是助手"}
    assert sent[1]["content"][0] == {"type": "text", "text": "看图"}
    assert sent[1]["content"][1]["image_url"]["url"] == "https://example.com/a.png"
    assert sent[1]["content"][2]["image_url"]["url"] == "data:image/png;base64,aGVsbG8="
    assert "thinking" not in sent[2]
    assert "reasoning_content" not in sent[2]
    assert sent[2]["tool_calls"][0]["id"] == "call_1"
    assert sent[3] == {"role": "tool", "content": "晴", "tool_call_id": "call_1"}


@pytest.mark.asyncio
async def test_stream_aggregates_text_reasoning_tool_fragments_usage_and_keepalive() -> None:
    sse_lines = [
        ": keepalive",
        "",
        _sse({"choices": [{"delta": {"reasoning_content": "想"}, "finish_reason": None}]}),
        "",
        _sse({"choices": [{"delta": {"content": "你"}, "finish_reason": None}]}),
        _sse({"choices": [{"delta": {"content": "好"}, "finish_reason": None}]}),
        _sse(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "c1",
                                    "function": {"name": "get_", "arguments": '{"city": '},
                                }
                            ]
                        }
                    }
                ]
            }
        ),
        _sse(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "function": {"name": "weather", "arguments": '"上海"}'},
                                }
                            ]
                        }
                    }
                ]
            }
        ),
        _sse({"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 7}}),
        _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
        "",
        "data: [DONE]",
    ]
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, content="\n".join(sse_lines).encode())

    aggregator = StreamAggregator()
    events: list[StreamEvent] = []
    async for event in _model(handler).stream(
        [Message(role="user", content="天气")], _tools(), ModelSettings()
    ):
        events.append(event)
        aggregator.feed(event)

    body = captured["body"]
    assert isinstance(body, dict)
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}

    response = aggregator.result()
    assert response.message.content == "你好"
    assert response.message.thinking == "想"
    assert response.finish_reason == "tool_calls"
    assert response.message.tool_calls == [
        ToolCall(id="c1", name="get_weather", arguments='{"city": "上海"}')
    ]
    assert response.usage.input_tokens == 5
    assert response.usage.output_tokens == 7
    assert [event.type for event in events].count("text") == 2


@pytest.mark.asyncio
async def test_stream_malformed_frame_raises_invalid_response() -> None:
    """坏帧是协议错误不是噪声:JSON 解析失败即 invalid_response,静默跳过会吞掉真回答。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"data: not-json\n\ndata: [DONE]\n\n")

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(handler).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        ):
            pass
    assert excinfo.value.error_type == "invalid_response"


@pytest.mark.asyncio
async def test_stream_network_and_timeout_errors_are_mapped() -> None:
    """流式首字节前失败与非流式同口径映射(ADR-003 降级判定依赖 error_type)。"""

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connect failed", request=request)

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(broken).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        ):
            pass
    assert excinfo.value.error_type == "server_error"
    assert excinfo.value.retryable is True

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=request)

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(slow).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        ):
            pass
    assert excinfo.value.error_type == "timeout"
    assert excinfo.value.retryable is True


@pytest.mark.asyncio
async def test_max_tokens_falls_back_to_profile() -> None:
    """§2.3 三层优先级:settings > Profile.max_output_tokens > 端默认。"""
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.clear()
        captured.update(json.loads(request.content))
        return _response(
            {
                "choices": [
                    {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                ]
            }
        )

    profile = ModelProfile(model="test-model", context_window=8192, max_output_tokens=512)
    model = _model(handler, profile=profile)
    await model.chat([Message(role="user", content="x")], [], ModelSettings())
    assert captured["max_tokens"] == 512  # settings 未设置 → 用 profile

    await model.chat([Message(role="user", content="x")], [], ModelSettings(max_output_tokens=64))
    assert captured["max_tokens"] == 64  # settings 显式值优先

    no_profile_cap = _model(handler)
    await no_profile_cap.chat([Message(role="user", content="x")], [], ModelSettings())
    assert "max_tokens" not in captured  # 两层都未设置 → 不下发,交 provider 默认


@pytest.mark.asyncio
async def test_stream_http_error_before_first_byte() -> None:
    """SSE 连上就 429 也算「首字节前」:状态码进错误对象,降级判定拿得到 error_type。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"message": "rate limited"}})

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(handler).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        ):
            pass
    assert excinfo.value.status_code == 429
    assert excinfo.value.error_type == "rate_limit"
    assert excinfo.value.retryable is True


@pytest.mark.asyncio
async def test_chat_http_error_mapping_and_retry_exhaustion() -> None:
    """5xx 重试到耗尽:attempts 记真实次数,status_code 带回给上层降级决策。"""
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(500, json={"error": {"message": "boom"}})

    settings = ModelSettings(retry=RetryPolicy(max_attempts=3, initial_backoff=0))
    with pytest.raises(ModelAPIError) as excinfo:
        await _model(handler, settings=settings).chat(
            [Message(role="user", content="x")], [], settings
        )
    assert attempts["n"] == 3
    assert excinfo.value.error_type == "server_error"
    assert excinfo.value.status_code == 500


@pytest.mark.asyncio
async def test_chat_auth_error_is_not_retried() -> None:
    """401 重试无意义还烧配额:auth_error 一次即返,retryable=False。"""
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(401, json={"error": {"message": "bad key"}})

    settings = ModelSettings()
    with pytest.raises(ModelAPIError) as excinfo:
        await _model(handler, settings=settings).chat(
            [Message(role="user", content="x")], [], settings
        )
    assert attempts["n"] == 1
    assert excinfo.value.error_type == "auth_error"
    assert excinfo.value.retryable is False


@pytest.mark.asyncio
async def test_chat_timeout_maps_to_retryable_timeout_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    settings = ModelSettings(retry=RetryPolicy(max_attempts=2, initial_backoff=0))
    with pytest.raises(ModelAPIError) as excinfo:
        await _model(handler, settings=settings).chat(
            [Message(role="user", content="x")], [], settings
        )
    assert excinfo.value.error_type == "timeout"
    # T2-9 口径:超时本身可重试,但 max_attempts 用尽后抛的是「不可再重试」的收口错误,
    # 上层该拿它去降级换模型,而不是继续退避(流式不重试,仍保持 retryable=True)
    assert excinfo.value.retryable is False
    assert "已尝试 2 次" in excinfo.value.message


@pytest.mark.asyncio
async def test_invalid_json_and_missing_choices_raise_invalid_response() -> None:
    """非 JSON 响应与空 choices 都按 invalid_response:HTML 错误页不能被当成回答。"""

    def bad_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>oops</html>")

    with pytest.raises(ModelAPIError) as excinfo:
        await _model(bad_json).chat([Message(role="user", content="x")], [], ModelSettings())
    assert excinfo.value.error_type == "invalid_response"

    def no_choices(request: httpx.Request) -> httpx.Response:
        return _response({"choices": [], "usage": {}})

    with pytest.raises(ModelAPIError):
        await _model(no_choices).chat([Message(role="user", content="x")], [], ModelSettings())


@pytest.mark.parametrize("field", REASONING_CONTENT_KEYS)
def test_reasoning_key_table_maps_every_vendor_field(field: str) -> None:
    """reasoning 字段映射表夹具:DeepSeek / Qwen / GLM / Kimi / 豆包 + 兼容端点。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return _response(
            {
                "choices": [
                    {
                        "message": {"content": "答案", field: "思考过程"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"completion_tokens_details": {"reasoning_tokens": 11}},
            }
        )

    # 局部事件循环:同步参数化用例里用 asyncio.run 规避 pytest-asyncio 的 async fixture 限制
    import asyncio

    response = asyncio.run(
        _model(handler).chat([Message(role="user", content="x")], [], ModelSettings())
    )
    assert response.message.thinking == "思考过程"
    assert response.usage.reasoning_tokens == 11


@pytest.mark.parametrize(
    "raw,has_tools,expected",
    [
        ("stop", False, "stop"),
        ("length", False, "length"),
        ("content_filter", False, "content_filter"),
        ("weird", False, "stop"),
        (None, True, "tool_calls"),
        (None, False, "stop"),
    ],
)
def test_finish_reason_mapping(raw: object, has_tools: bool, expected: str) -> None:
    """词表收敛 + 兜底:未登记值折 stop;省略 finish_reason 时按有无 tool_calls 推断(§2.1)。"""

    def handler(request: httpx.Request) -> httpx.Response:
        message: dict[str, object] = {"content": "x"}
        if has_tools:
            message["tool_calls"] = [{"id": "c1", "function": {"name": "t", "arguments": "{}"}}]
        return _response({"choices": [{"message": message, "finish_reason": raw}], "usage": {}})

    import asyncio

    response = asyncio.run(
        _model(handler).chat([Message(role="user", content="x")], [], ModelSettings())
    )
    assert response.finish_reason == expected


@pytest.mark.asyncio
async def test_provider_extra_overrides_public_payload_fields() -> None:
    """extra 是逃生舱:键直写请求体顶层且优先于 settings,专治方言未收录的端点参数。"""
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return _response(
            {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}
        )

    model = _model(
        handler,
        provider=Provider(
            name="ollama",
            base_url=BASE_URL,
            extra={"num_ctx": 4096, "temperature": 0.9},
        ),
    )
    await model.chat([Message(role="user", content="x")], [], ModelSettings(temperature=0.1))
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["num_ctx"] == 4096
    assert body["temperature"] == 0.9


def test_ollama_thin_config_is_keyless_and_hits_local_endpoint() -> None:
    """本地端点免密钥:干脆不带 Authorization 头,而不是带空密钥——两种语义必须分开。"""
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return _response(
            {
                "choices": [{"message": {"content": "本地模型"}, "finish_reason": "stop"}],
                "usage": {},
            }
        )

    import asyncio

    model = create_ollama("qwen3:14b", transport=httpx.MockTransport(handler))
    response = asyncio.run(model.chat([Message(role="user", content="hi")], [], ModelSettings()))
    assert response.message.content == "本地模型"
    assert seen["url"] == "http://127.0.0.1:11434/v1/chat/completions"
    assert seen["auth"] is None


def test_missing_base_url_is_config_error() -> None:
    import asyncio

    model = _model(
        lambda request: httpx.Response(200, json={}),
        provider=Provider(name="custom"),
    )
    with pytest.raises(MainspringError):
        asyncio.run(model.chat([Message(role="user", content="x")], [], ModelSettings()))
