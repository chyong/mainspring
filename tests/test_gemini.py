"""T3-2:Gemini 原生方言——schema 清洗表逐关键字 / functionDeclarations / SSE / 错误分类。

与 OpenAI 兼容方言的差异点全部钉死,防止「顺手对齐 OpenAI 习惯」式的回归:

① **schema 清洗表是白名单语义**:GEMINI_SCHEMA_RULES 逐关键字决定去留与改写,表外
   关键字(含 x-vendor 扩展)一律丢弃;anyOf+null 折 nullable、type 数组折单类型、
   const 折单值 enum、本地 $ref 内联、远端 $ref 整体丢弃,且清洗不得改动入参 schema;
② **functionResponse 按函数名匹配**(不是 call id),response 必须是结构体;映射不上
   函数名时退回 call id,让 provider 明确报 unknown function,好过静默错配;
③ **finishReason 词表收敛**:SAFETY 家族(SAFETY / RECITATION / PROHIBITED_CONTENT /
   BLOCKLIST / SPII)折成 content_filter,厂商新增值兜底为 stop;promptFeedback 的
   blockReason 同样映射 content_filter 且不抛异常。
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
from mainspring.providers.gemini import (
    GEMINI_SCHEMA_RULES,
    GeminiModel,
    clean_schema_for_gemini,
    create_model,
)
from mainspring.types import ImagePart, Message, TextPart, ToolCall, ToolSpec
from pydantic import SecretStr

BASE_URL = "https://generativelanguage.googleapis.com"
Handler = Callable[[httpx.Request], httpx.Response]


def _profile(**overrides: Any) -> ModelProfile:
    base: dict[str, Any] = {
        "model": "gemini-test",
        "context_window": 1000000,
        "supports_tools": True,
        "supports_vision": True,
        "supports_json": "json_schema",
    }
    base.update(overrides)
    return ModelProfile(**base)


def _model(
    handler: Handler,
    *,
    profile: ModelProfile | None = None,
    provider: Provider | None = None,
) -> GeminiModel:
    return GeminiModel(
        profile=profile or _profile(),
        provider=provider
        or Provider(name="gemini", base_url=BASE_URL, api_key=SecretStr("goog-test")),
        transport=httpx.MockTransport(handler),
    )


def _json_response(payload: dict[str, Any], status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, content=json.dumps(payload).encode())


def _text_response(text: str, *, reason: str = "STOP") -> httpx.Response:
    return _json_response(
        {
            "candidates": [
                {"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": reason}
            ],
            "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 4},
        }
    )


def _sse(*chunks: dict[str, Any]) -> bytes:
    return "\n".join(f"data: {json.dumps(chunk)}" for chunk in chunks).encode()


TOOLS = [
    ToolSpec(
        name="add",
        description="相加",
        parameters={
            "type": "object",
            "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
            "required": ["a", "b"],
        },
    )
]


# ---------------------------------------------------------------- schema 清洗表


@pytest.mark.parametrize(
    "keyword", sorted(k for k, v in GEMINI_SCHEMA_RULES.items() if v == "drop")
)
def test_dropped_keywords_never_reach_the_wire(keyword: str) -> None:
    """清洗表里标 drop 的关键字逐条验证:出现即被剔除(不是靠递归顺手跳过)。"""
    schema = {
        "type": "object",
        "properties": {"x": {"type": "string"}},
        keyword: {"anything": True} if keyword not in ("required",) else ["x"],
    }
    cleaned = clean_schema_for_gemini(schema)
    assert keyword not in cleaned


def test_kept_keywords_pass_through_and_unknown_are_dropped() -> None:
    """keep 侧逐字段验收:白名单内(含 propertyOrdering、format)原样保留,表外即丢。"""
    schema = {
        "type": "object",
        "title": "参数",
        "description": "对象说明",
        "properties": {
            "name": {
                "type": "string",
                "minLength": 1,
                "maxLength": 8,
                "enum": ["a", "b"],
                "description": "名字",
                "format": "hostname",
            },
            "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
            "score": {"type": "number", "minimum": 0, "maximum": 1},
        },
        "required": ["name"],
        "propertyOrdering": ["name"],
        "x-vendor-extension": "should-be-dropped",  # 表外关键字:一律丢
    }
    cleaned = clean_schema_for_gemini(schema)
    assert cleaned["title"] == "参数"
    assert cleaned["required"] == ["name"]
    assert cleaned["propertyOrdering"] == ["name"]
    assert "x-vendor-extension" not in cleaned
    name = cleaned["properties"]["name"]
    assert name["minLength"] == 1 and name["maxLength"] == 8
    assert name["enum"] == ["a", "b"] and name["format"] == "hostname"
    assert cleaned["properties"]["tags"]["items"] == {"type": "string"}
    assert cleaned["properties"]["score"]["minimum"] == 0


def test_nullable_any_of_collapses_and_const_becomes_single_enum() -> None:
    """Pydantic 产物是重灾区:anyOf+null 折 nullable、const 折单值 enum,各归各位。"""
    # Pydantic 的 `str | None` 长这样,原样下发 Gemini 会当必填
    schema = {
        "type": "object",
        "properties": {
            "comment": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "description": "可空注释",
            },
            "mode": {"const": "fast"},
            "varying": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        },
    }
    cleaned = clean_schema_for_gemini(schema)
    comment = cleaned["properties"]["comment"]
    assert comment["type"] == "string"
    assert comment["nullable"] is True
    assert comment["description"] == "可空注释"
    assert cleaned["properties"]["mode"] == {"enum": ["fast"]}
    # 非 null 的 anyOf 原样保留(Gemini 支持多分支)
    assert cleaned["properties"]["varying"]["anyOf"] == [{"type": "string"}, {"type": "integer"}]


def test_type_array_becomes_single_type_with_nullable() -> None:
    """type 数组折单类型 + nullable:纯 null 数组也折成 string,不向 Gemini 发空类型。"""
    cleaned = clean_schema_for_gemini({"type": ["string", "null"]})
    assert cleaned == {"type": "string", "nullable": True}
    assert clean_schema_for_gemini({"type": ["null"]}) == {"type": "string", "nullable": True}


def test_local_ref_is_inlined_and_remote_ref_dropped() -> None:
    schema = {
        "type": "object",
        "properties": {
            "point": {"$ref": "#/$defs/Point", "description": "坐标"},
            "remote": {"$ref": "https://example.com/schema.json#/X"},
        },
        "$defs": {
            "Point": {
                "type": "object",
                "properties": {"x": {"type": "number"}},
                "additionalProperties": False,
            }
        },
    }
    cleaned = clean_schema_for_gemini(schema)
    point = cleaned["properties"]["point"]
    assert point["type"] == "object"
    assert point["properties"] == {"x": {"type": "number"}}
    assert point["description"] == "坐标"
    assert "additionalProperties" not in point
    # 远端引用:类型信息拿不到就整体丢弃,不留悬空 $ref
    assert cleaned["properties"]["remote"] == {}


def test_schema_cleaning_does_not_mutate_input() -> None:
    """清洗必须无副作用:schema 是共享对象,原地改写会污染后续所有请求。"""
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "additionalProperties": False,
    }
    original = json.dumps(schema, sort_keys=True)
    clean_schema_for_gemini(schema)
    assert json.dumps(schema, sort_keys=True) == original


# ---------------------------------------------------------------- 请求构造


async def test_request_maps_system_tools_and_auth_header() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return _text_response("好的")

    response = await _model(handler).chat(
        [Message(role="system", content="你是助手"), Message(role="user", content="你好")],
        TOOLS,
        ModelSettings(max_output_tokens=128, temperature=0.2),
    )

    body = captured["body"]
    assert captured["url"] == f"{BASE_URL}/v1beta/models/gemini-test:generateContent"
    # 密钥走请求头,不进 URL
    assert captured["headers"]["x-goog-api-key"] == "goog-test"
    assert "key=" not in captured["url"]
    assert body["systemInstruction"] == {"parts": [{"text": "你是助手"}]}
    assert body["contents"] == [{"role": "user", "parts": [{"text": "你好"}]}]
    declarations = body["tools"][0]["functionDeclarations"]
    assert declarations[0]["name"] == "add"
    assert declarations[0]["parameters"]["properties"]["a"] == {"type": "integer"}
    assert body["generationConfig"]["maxOutputTokens"] == 128
    assert body["generationConfig"]["temperature"] == 0.2
    assert response.message.text_content() == "好的"
    assert response.usage.input_tokens == 9


async def test_tool_chain_maps_function_call_and_response_by_name() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return _text_response("算好了")

    await _model(handler).chat(
        [
            Message(role="user", content="算 1+2"),
            Message(
                role="assistant",
                content="我算一下",
                thinking="先想",
                thinking_signature="sig-9",
                tool_calls=[ToolCall(id="c1", name="add", arguments='{"a": 1, "b": 2}')],
            ),
            Message(role="tool", content="3", tool_call_id="c1"),
            Message(role="user", content="谢谢"),
        ],
        TOOLS,
        ModelSettings(),
    )

    contents = captured["body"]["contents"]
    assert [content["role"] for content in contents] == ["user", "model", "user"]
    model_parts = contents[1]["parts"]
    assert model_parts[0] == {"text": "先想", "thought": True, "thoughtSignature": "sig-9"}
    assert model_parts[1] == {"text": "我算一下"}
    assert model_parts[2] == {"functionCall": {"name": "add", "args": {"a": 1, "b": 2}}}
    # functionResponse 按函数名匹配,不是 call id;且 response 必须是结构体
    tail = contents[2]["parts"]
    assert tail[0] == {"functionResponse": {"name": "add", "response": {"content": "3"}}}
    assert tail[1] == {"text": "谢谢"}


async def test_tool_result_without_known_call_falls_back_and_error_key() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return _text_response("ok")

    await _model(handler).chat(
        [
            Message(role="user", content="x"),
            Message(role="tool", content="工具失败", tool_call_id="c999", tool_is_error=True),
            Message(role="assistant", content="", thinking="只有思考"),
        ],
        [],
        ModelSettings(),
    )
    contents = captured["body"]["contents"]
    # 相邻同角色合并:tool 消息并进上一条 user content
    assert [content["role"] for content in contents] == ["user", "model"]
    # 映射不上函数名时退回 call id:provider 会明确报 unknown function,好过静默错配
    assert contents[0]["parts"][1] == {
        "functionResponse": {"name": "c999", "response": {"error": "工具失败"}}
    }
    # 空 content 的 assistant 只剩 thinking part 时依然出站
    assert contents[1]["parts"] == [{"text": "只有思考", "thought": True}]


async def test_image_parts_and_invalid_arguments() -> None:
    """图像部件按来源分流(base64→inlineData,URL→fileData);arguments 非 JSON 折成空 args。"""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return _text_response("ok")

    content = [
        TextPart(text="看图"),
        ImagePart(data="QUJD", media_type="image/png"),
        ImagePart(url="https://example.com/a.png"),
    ]
    await _model(handler).chat(
        [
            Message(role="user", content=content),
            Message(
                role="assistant",
                tool_calls=[
                    ToolCall(id="c1", name="add", arguments="not-json"),
                    ToolCall(id="c2", name="add", arguments="[1]"),
                ],
            ),
        ],
        TOOLS,
        ModelSettings(),
    )
    parts = captured["body"]["contents"][0]["parts"]
    assert parts[1] == {"inlineData": {"mimeType": "image/png", "data": "QUJD"}}
    assert parts[2] == {"fileData": {"mimeType": "", "fileUri": "https://example.com/a.png"}}
    calls = captured["body"]["contents"][1]["parts"]
    assert calls[0]["functionCall"]["args"] == {}
    assert calls[1]["functionCall"]["args"] == {}


async def test_thinking_config_only_when_profile_supports_reasoning() -> None:
    """thinkingConfig 只在 Profile 声明推理能力时出站:能力标志驱动,不靠端点报错兜底。"""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return _text_response("ok")

    await _model(handler).chat(
        [Message(role="user", content="x")], [], ModelSettings(reasoning_effort="high")
    )
    assert "thinkingConfig" not in captured["body"].get("generationConfig", {})

    await _model(handler, profile=_profile(supports_reasoning=True)).chat(
        [Message(role="user", content="x")], [], ModelSettings(reasoning_effort="high")
    )
    assert captured["body"]["generationConfig"]["thinkingConfig"] == {
        "thinkingBudget": 16384,
        "includeThoughts": True,
    }


# ---------------------------------------------------------------- 响应解析


async def test_response_maps_thought_signature_function_call_and_usage() -> None:
    """入站映射逐项:thought 签名还原、非字典部件跳过、functionCall 缺 id 补 call_* 前缀。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {"text": "先想一下", "thought": True, "thoughtSignature": "sig-1"},
                                "非字典部件按跳过处理",
                                {"text": "我来算"},
                                {"functionCall": {"name": "add", "args": {"a": 2, "b": 3}}},
                            ],
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 11,
                    "candidatesTokenCount": 7,
                    "cachedContentTokenCount": 5,
                    "thoughtsTokenCount": 3,
                },
            }
        )

    response = await _model(handler).chat(
        [Message(role="user", content="算")], TOOLS, ModelSettings()
    )
    message = response.message
    assert message.thinking == "先想一下"
    assert message.thinking_signature == "sig-1"
    assert message.text_content() == "我来算"
    assert message.tool_calls[0].name == "add"
    assert message.tool_calls[0].arguments == '{"a": 2, "b": 3}'
    assert message.tool_calls[0].id.startswith("call_")
    # 有工具调用时即便 finishReason=STOP 也按 tool_calls 收口(否则循环会丢工具)
    assert response.finish_reason == "tool_calls"
    assert response.usage.cache_read_tokens == 5
    assert response.usage.reasoning_tokens == 3


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("STOP", "stop"),
        ("MAX_TOKENS", "length"),
        ("SAFETY", "content_filter"),
        ("RECITATION", "content_filter"),
        ("PROHIBITED_CONTENT", "content_filter"),
        ("BLOCKLIST", "content_filter"),
        ("SPII", "content_filter"),
        ("MALFORMED_FUNCTION_CALL", "stop"),
        ("OTHER", "stop"),
        ("BRAND_NEW", "stop"),
    ],
)
async def test_finish_reason_vocabulary(reason: str, expected: str) -> None:
    """词表逐项验收:MAX_TOKENS→length,SAFETY 家族→content_filter,未登记值兜底 stop。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            {"candidates": [{"content": {"parts": [{"text": "x"}]}, "finishReason": reason}]}
        )

    response = await _model(handler).chat([Message(role="user", content="x")], [], ModelSettings())
    assert response.finish_reason == expected


async def test_blocked_prompt_maps_to_content_filter_without_raising() -> None:
    """promptFeedback.blockReason 也是拦截路径:映射 content_filter 并附原因,不抛异常。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            {"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": {"promptTokenCount": 4}}
        )

    response = await _model(handler).chat([Message(role="user", content="x")], [], ModelSettings())
    assert response.finish_reason == "content_filter"
    assert "SAFETY" in response.message.text_content()
    assert response.usage.input_tokens == 4


async def test_empty_candidate_without_block_reason_is_invalid_response() -> None:
    """candidates 为空且无 blockReason:既非正常回答也非拦截,按 invalid_response 报错。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response({"candidates": []})

    with pytest.raises(ModelAPIError) as excinfo:
        await _model(handler).chat([Message(role="user", content="x")], [], ModelSettings())
    assert excinfo.value.error_type == "invalid_response"


async def test_odd_usage_and_candidate_shapes_are_tolerated() -> None:
    """脏 usage(计数写成字符串、null)一律折 0:统计路径宁可少记,不许抛异常。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            {
                "candidates": [{"content": {"parts": []}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": "many", "candidatesTokenCount": None},
            }
        )

    response = await _model(handler).chat([Message(role="user", content="x")], [], ModelSettings())
    assert response.usage.input_tokens == 0
    assert response.usage.budget_tokens == 0


# ---------------------------------------------------------------- 流式


async def test_stream_aggregates_parts_usage_and_finish() -> None:
    body = _sse(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": "先想", "thought": True, "thoughtSignature": "sig-s"}]
                    }
                }
            ],
            "usageMetadata": {"promptTokenCount": 6},
        },
        {"candidates": [{"content": {"parts": [{"text": "我来"}, {"text": "算"}]}}]},
        {
            "candidates": [
                {"content": {"parts": [{"functionCall": {"name": "add", "args": {"a": 1}}}]}}
            ]
        },
        {"candidates": [{"finishReason": "STOP"}], "usageMetadata": {"candidatesTokenCount": 4}},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    aggregator = StreamAggregator()
    async for event in _model(handler).stream(
        [Message(role="user", content="算")], TOOLS, ModelSettings()
    ):
        aggregator.feed(event)
    result = aggregator.result()

    assert result.message.thinking == "先想"
    assert result.message.thinking_signature == "sig-s"
    assert result.message.text_content() == "我来算"
    assert result.message.tool_calls[0].name == "add"
    assert result.message.tool_calls[0].arguments == '{"a": 1}'
    assert result.finish_reason == "tool_calls"
    assert result.usage.input_tokens == 6
    assert result.usage.output_tokens == 4


async def test_stream_errors_and_bad_frames() -> None:
    """流式故障三分类:HTTP 错误体看 error.status(429→rate_limit),超时与坏帧各自归类。"""

    def http_error(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            content=json.dumps(
                {"error": {"status": "RESOURCE_EXHAUSTED", "message": "超配额"}}
            ).encode(),
        )

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(http_error).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        ):
            pass
    assert excinfo.value.error_type == "rate_limit"
    assert "超配额" in str(excinfo.value)

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(timeout).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        ):
            pass
    assert excinfo.value.error_type == "timeout"

    def bad(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"data: not-json")

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(bad).stream([Message(role="user", content="x")], [], ModelSettings()):
            pass
    assert excinfo.value.error_type == "invalid_response"


async def test_stream_ignores_control_and_empty_frames() -> None:
    """SSE 注释行、空行、无 parts 的 data 帧都是噪声:忽略但不报错、不产事件。"""
    lines = [": ping", "", 'data: {"candidates": []}']

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content="\n".join(lines).encode())

    events = [
        event
        async for event in _model(handler).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        )
    ]
    assert events == []


# ---------------------------------------------------------------- 错误与装配


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (429, '{"error": {"status": "RESOURCE_EXHAUSTED"}}', "rate_limit"),
        (401, '{"error": {"status": "UNAUTHENTICATED"}}', "auth_error"),
        (403, "plain denied", "auth_error"),
        (400, '{"error": {"status": "INVALID_ARGUMENT", "message": "参数错"}}', "invalid_request"),
        (500, '{"error": {"status": "INTERNAL"}}', "server_error"),
        (503, '{"error": {"status": "UNAVAILABLE"}}', "server_error"),
        (504, '{"error": {"status": "DEADLINE_EXCEEDED"}}', "timeout"),
        (418, "teapot", "unknown"),
        (404, '{"unexpected": true}', "invalid_request"),
    ],
)
async def test_http_error_classification(status: int, body: str, expected: str) -> None:
    """分类只看状态码与 error.status:纯文本体(403)也归 auth_error,登记外的码(418)落 unknown。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=body.encode())

    with pytest.raises(ModelAPIError) as excinfo:
        await _model(handler).chat(
            [Message(role="user", content="x")],
            [],
            ModelSettings(retry=RetryPolicy(max_attempts=1)),
        )
    assert excinfo.value.error_type == expected


async def test_chat_retry_network_and_bad_payload() -> None:
    """503 重试后成功且 attempts 如实;网络中断归 server_error;坏 payload 归 invalid_response。"""
    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, content=b'{"error": {"status": "UNAVAILABLE"}}')
        return _text_response("第二次成功")

    response = await _model(flaky).chat(
        [Message(role="user", content="x")],
        [],
        ModelSettings(retry=RetryPolicy(max_attempts=3, initial_backoff=0)),
    )
    assert response.attempts == 2

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    with pytest.raises(ModelAPIError) as excinfo:
        await _model(broken).chat([Message(role="user", content="x")], [], ModelSettings())
    assert excinfo.value.error_type == "server_error"

    for payload in (b"not-json", b"[1]"):
        with pytest.raises(ModelAPIError) as excinfo:
            await _model(lambda request, p=payload: httpx.Response(200, content=p)).chat(
                [Message(role="user", content="x")], [], ModelSettings()
            )
        assert excinfo.value.error_type == "invalid_response"


async def test_missing_base_url_is_mainspring_error() -> None:
    """配置缺 base_url 在调用期报 MainspringError,不进 ModelAPIError 的重试 / 降级通道。"""
    model = _model(lambda request: _text_response("x"), provider=Provider(name="gemini"))
    with pytest.raises(MainspringError):
        await model.chat([Message(role="user", content="x")], [], ModelSettings())


def test_vertex_path_override_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Vertex 不是新方言:provider.extra.endpoint_path 覆盖 URL 模板即可接入。"""
    monkeypatch.setenv("GOOGLE_API_KEY", "goog-vertex")
    vertex = Provider(
        name="vertex",
        base_url="https://us-central1-aiplatform.googleapis.com",
        api_key=SecretStr("goog-vertex"),
        extra={
            "endpoint_path": (
                "/v1/projects/demo/locations/us-central1/publishers/google/models/"
                "{model}:generateContent"
            )
        },
    )
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return _text_response("vertex 回答")

    import asyncio

    response = asyncio.run(
        _model(handler, provider=vertex).chat(
            [Message(role="user", content="x")], [], ModelSettings()
        )
    )
    assert response.message.text_content() == "vertex 回答"
    assert captured["url"] == (
        "https://us-central1-aiplatform.googleapis.com/v1/projects/demo/locations/"
        "us-central1/publishers/google/models/gemini-test:generateContent"
    )


def test_create_model_and_config_layer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "goog-from-env")
    model = create_model("gemini-test")
    assert model.provider.api_key is not None
    assert model.provider.api_key.get_secret_value() == "goog-from-env"
    assert isinstance(build_model(ModelConfig(provider="gemini", model="gemini-test")), GeminiModel)


async def test_stream_network_error_and_chat_timeout() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(broken).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        ):
            pass
    assert excinfo.value.error_type == "server_error"

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    with pytest.raises(ModelAPIError) as excinfo:
        await _model(timeout).chat([Message(role="user", content="x")], [], ModelSettings())
    assert excinfo.value.error_type == "timeout"


async def test_stream_non_object_frame_is_invalid_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"data: [1]")

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in _model(handler).stream(
            [Message(role="user", content="x")], [], ModelSettings()
        ):
            pass
    assert excinfo.value.error_type == "invalid_response"


async def test_empty_message_and_missing_content_are_tolerated() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return _json_response({"candidates": [{"finishReason": "STOP"}]})

    response = await _model(handler).chat(
        [
            Message(role="user", content="问"),
            Message(role="assistant", content=""),  # 无 parts:出站直接略过
        ],
        [],
        ModelSettings(),
    )
    assert [content["role"] for content in captured["body"]["contents"]] == ["user"]
    # candidate 缺 content 时按空回答收口,不当格式错误
    assert response.message.text_content() == ""
    assert response.finish_reason == "stop"


@pytest.mark.parametrize(
    ("status", "expected"),
    [(429, "rate_limit"), (401, "auth_error"), (413, "invalid_request"), (402, "unknown")],
)
async def test_status_only_fallback_without_error_status_field(status: int, expected: str) -> None:
    """错误体不含 error.status 时按状态码兜底:413 归 invalid_request,登记外的 402 落 unknown。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=b"plain body")

    with pytest.raises(ModelAPIError) as excinfo:
        await _model(handler).chat(
            [Message(role="user", content="x")],
            [],
            ModelSettings(retry=RetryPolicy(max_attempts=1)),
        )
    assert excinfo.value.error_type == expected


async def test_candidate_with_non_list_parts_is_tolerated() -> None:
    """parts 写成字符串也兜成空回答:厂商格式小偏差不升级成崩溃。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response({"candidates": [{"content": {"parts": "oops"}}]})

    response = await _model(handler).chat([Message(role="user", content="x")], [], ModelSettings())
    assert response.message.text_content() == ""


def test_schema_cleaning_handles_scalars_and_deep_nesting() -> None:
    # 非 dict 节点(值写成标量的脏 schema)原样返回,不当异常
    assert clean_schema_for_gemini({"properties": {"x": "not-a-schema"}}) == {
        "properties": {"x": "not-a-schema"}
    }

    # 递归保护:嵌套 20 层时在 16 层截断为空对象,不会无限展开
    deep: dict[str, Any] = {"type": "object"}
    cursor = deep
    for _ in range(20):
        nxt: dict[str, Any] = {"type": "object"}
        cursor["properties"] = {"child": nxt}
        cursor = nxt
    cleaned = clean_schema_for_gemini(deep)
    depth = 0
    node = cleaned
    while "properties" in node:
        node = node["properties"]["child"]
        depth += 1
    assert depth == 17  # 第 17 层起被截断为空对象
    assert node == {}
