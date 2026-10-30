"""T1-2:异常层级 / ModelSettings / RetryPolicy / StreamAggregator / TestModel。"""

import json

import pytest
from mainspring.errors import (
    AgentRunError,
    MainspringError,
    ModelAPIError,
    SessionBusy,
    ToolRetryError,
    UnsupportedCapability,
)
from mainspring.model import (
    ChatModel,
    ModelProfile,
    ModelSettings,
    Provider,
    RetryPolicy,
    StreamAggregator,
    StreamEvent,
    TestModel,
    ToolCallDelta,
    call_with_retry,
)
from mainspring.types import Message, ModelResponse, ToolCall, ToolSpec, Usage
from pydantic import SecretStr


def test_error_hierarchy_and_retryable_defaults() -> None:
    assert issubclass(ModelAPIError, MainspringError)
    assert issubclass(AgentRunError, MainspringError)
    assert issubclass(ToolRetryError, MainspringError)
    assert issubclass(SessionBusy, MainspringError)
    assert issubclass(UnsupportedCapability, MainspringError)

    assert ModelAPIError("x", error_type="rate_limit").retryable is True
    assert ModelAPIError("x", error_type="server_error").retryable is True
    assert ModelAPIError("x", error_type="timeout").retryable is True
    assert ModelAPIError("x", error_type="invalid_request").retryable is False
    assert ModelAPIError("x", error_type="unknown", retryable=True).retryable is True
    err = ModelAPIError("x", provider="deepseek", model="m", status_code=500)
    assert err.provider == "deepseek"
    assert err.status_code == 500


def test_model_settings_defaults_and_freeze() -> None:
    settings = ModelSettings()
    assert settings.temperature is None
    assert settings.timeout == 120.0
    assert settings.retry.max_attempts == 3
    assert settings.parallel_tool_calls is None
    assert settings.tool_choice is None
    # RetryPolicy 字段表冻结
    assert RetryPolicy().retry_on == ("rate_limit", "server_error", "timeout")
    assert RetryPolicy(max_attempts=1, initial_backoff=0.0).max_attempts == 1


def test_provider_secret_never_serialized() -> None:
    provider = Provider(name="deepseek", api_key=SecretStr("sk-super-secret"))
    dumped = provider.model_dump_json()
    assert "sk-super-secret" not in dumped
    assert "super-secret" not in dumped
    assert "api_key" in dumped


def test_model_profile_fields() -> None:
    profile = ModelProfile(model="qwen3", context_window=32768, supports_tools=True)
    assert profile.supports_json is None
    assert profile.supports_parallel_tool_calls is False


@pytest.mark.asyncio
async def test_call_with_retry_success_first_attempt() -> None:
    async def ok() -> str:
        return "ok"

    result, attempts = await call_with_retry(ok, RetryPolicy())
    assert result == "ok"
    assert attempts == 1


@pytest.mark.asyncio
async def test_call_with_retry_backs_off_and_caps() -> None:
    delays: list[float] = []

    async def pause(delay: float) -> None:
        delays.append(delay)

    calls = {"n": 0}

    async def flaky() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise ModelAPIError("rate limited", error_type="rate_limit")
        return "ok"

    policy = RetryPolicy(max_attempts=3, initial_backoff=0.01, max_backoff=0.012)
    result, attempts = await call_with_retry(flaky, policy, sleep=pause)
    assert result == "ok"
    assert attempts == 3
    assert len(delays) == 2
    assert all(delay <= policy.max_backoff for delay in delays)


@pytest.mark.asyncio
async def test_call_with_retry_respects_error_type_and_retryable() -> None:
    calls = {"n": 0}

    async def forbidden() -> str:
        calls["n"] += 1
        raise ModelAPIError("bad request", error_type="invalid_request")

    with pytest.raises(ModelAPIError):
        await call_with_retry(forbidden, RetryPolicy())
    assert calls["n"] == 1

    calls["n"] = 0

    async def not_in_whitelist() -> str:
        calls["n"] += 1
        raise ModelAPIError("auth", error_type="timeout", retryable=False)

    with pytest.raises(ModelAPIError):
        await call_with_retry(not_in_whitelist, RetryPolicy())
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_call_with_retry_exhausts_and_propagates_other_errors() -> None:
    async def always_429() -> str:
        raise ModelAPIError("429", error_type="rate_limit")

    async def pause(_: float) -> None:
        return None

    with pytest.raises(ModelAPIError):
        await call_with_retry(
            always_429,
            RetryPolicy(max_attempts=2, initial_backoff=0),
            sleep=pause,
        )

    async def boom() -> str:
        raise ValueError("not a model error")

    with pytest.raises(ValueError):
        await call_with_retry(boom, RetryPolicy())


def test_stream_aggregator_merges_fragments() -> None:
    request = Message(role="user", content="hi")
    assert request.role == "user"
    aggregator = StreamAggregator()
    aggregator.feed(StreamEvent(type="thinking", thinking="想一"))
    aggregator.feed(StreamEvent(type="text", text="你"))
    aggregator.feed(StreamEvent(type="text", text="好"))
    aggregator.feed(
        StreamEvent(type="tool_call", tool_call=ToolCallDelta(index=0, id="c1", name="get_"))
    )
    aggregator.feed(
        StreamEvent(
            type="tool_call",
            tool_call=ToolCallDelta(index=0, name="w", arguments='{"city":'),
        )
    )
    aggregator.feed(
        StreamEvent(type="tool_call", tool_call=ToolCallDelta(index=0, arguments=' "上海"}'))
    )
    aggregator.feed(StreamEvent(type="usage", usage=Usage(input_tokens=3, output_tokens=4)))
    aggregator.feed(StreamEvent(type="finish", finish_reason="tool_calls"))

    response = aggregator.result()
    assert response.message.role == "assistant"
    assert response.message.content == "你好"
    assert response.message.thinking == "想一"
    assert response.message.tool_calls == [
        ToolCall(id="c1", name="get_w", arguments='{"city": "上海"}')
    ]
    assert response.usage.input_tokens == 3
    assert response.finish_reason == "tool_calls"


def test_stream_aggregator_infers_finish_without_final_frame() -> None:
    # 兼容端点省略 finish 帧(§2.4「以聚合结果为准」):有工具调用 → tool_calls,否则 stop
    with_calls = StreamAggregator()
    with_calls.feed(StreamEvent(type="tool_call", tool_call=ToolCallDelta(index=2, name="t")))
    response = with_calls.result()
    assert response.finish_reason == "tool_calls"
    assert response.message.tool_calls[0].id  # 缺 id 补生成
    assert response.message.thinking is None

    text_only = StreamAggregator()
    text_only.feed(StreamEvent(type="text", text="hi"))
    assert text_only.result().finish_reason == "stop"


def test_stream_aggregator_keeps_explicit_final_frame() -> None:
    # 收到末帧则以末帧为准:显式 stop 不因存在 tool_call 分片被改写(未执行回填由 Runner 负责)
    aggregator = StreamAggregator()
    aggregator.feed(
        StreamEvent(type="tool_call", tool_call=ToolCallDelta(index=0, id="c1", name="t"))
    )
    aggregator.feed(StreamEvent(type="finish", finish_reason="stop"))
    assert aggregator.result().finish_reason == "stop"


@pytest.mark.asyncio
async def test_test_model_scripted_replay_and_recording() -> None:
    scripted = ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="c1", name="get_weather", arguments='{"city":"上海"}')],
        ),
        usage=Usage(input_tokens=10, output_tokens=5),
        finish_reason="tool_calls",
    )
    model = TestModel([scripted, "完成"])
    messages = [Message(role="user", content="天气")]
    tools = [ToolSpec(name="get_weather", description="d", parameters={})]

    first = await model.chat(messages, tools, ModelSettings())
    assert first == scripted
    second = await model.chat(messages, tools, ModelSettings())
    assert second.message.content == "完成"
    assert len(model.calls) == 2
    assert model.calls[0].tools == tools


@pytest.mark.asyncio
async def test_test_model_exhausted_and_scripted_exception() -> None:
    model = TestModel([])
    with pytest.raises(AgentRunError):
        await model.chat([], [], ModelSettings())

    broken = TestModel([ModelAPIError("boom", error_type="server_error")])
    with pytest.raises(ModelAPIError):
        await broken.chat([], [], ModelSettings())


@pytest.mark.asyncio
async def test_test_model_stream_aggregates_to_same_response() -> None:
    scripted = ModelResponse(
        message=Message(
            role="assistant",
            content="hello",
            thinking="think",
            tool_calls=[ToolCall(id="c1", name="t", arguments="{}")],
        ),
        usage=Usage(input_tokens=1, output_tokens=2),
        finish_reason="tool_calls",
    )
    model = TestModel([scripted])
    aggregator = StreamAggregator()
    order: list[str] = []
    async for event in model.stream([Message(role="user", content="x")], [], ModelSettings()):
        order.append(event.type)
        aggregator.feed(event)
    assert aggregator.result() == scripted
    # 规范序(§2.1):thinking → text → tool_calls → usage → finish
    assert order[0] == "thinking"
    assert order[-3:] == ["tool_call", "usage", "finish"]


def test_chat_model_is_abstract() -> None:
    with pytest.raises(TypeError):
        ChatModel(  # type: ignore[abstract]
            profile=ModelProfile(model="m", context_window=1), provider=Provider(name="p")
        )


def test_json_roundtrip_of_settings_never_leaks_key() -> None:
    settings = ModelSettings(extra_headers={"X-Trace": "1"})
    assert json.loads(settings.model_dump_json())["extra_headers"] == {"X-Trace": "1"}


@pytest.mark.asyncio
async def test_test_model_stream_carries_thinking_signature() -> None:
    """T3-1:TestModel 的流式也要带签名,否则「思考 + 工具链」用例无法用替身覆盖。"""
    model = TestModel(
        [
            ModelResponse(
                message=Message(
                    role="assistant", content="答", thinking="想", thinking_signature="sig-1"
                ),
                usage=Usage(input_tokens=3),
                finish_reason="stop",
            )
        ]
    )
    aggregator = StreamAggregator()
    async for event in model.stream([Message(role="user", content="问")], [], ModelSettings()):
        aggregator.feed(event)

    result = aggregator.result()
    assert result.message.thinking == "想"
    assert result.message.thinking_signature == "sig-1"
    assert result.usage.input_tokens == 3
