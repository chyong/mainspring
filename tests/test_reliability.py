"""T2-9:模型调用可靠性——错误分类表 / 退避重试 / 重试可见 / 并发限流。

三条验收线各有一组用例:
① 429 夹具回放的退避序列符合「指数 + 抖动 + 上限」,且重试耗尽转成不可重试错误;
② 重试次数经 ModelResponse.attempts 透传到 llm_call 事件(不是靠日志猜);
③ 限流包装器自身是 ChatModel,能与其它包装器任意叠加(组合而非继承)。

夹具用 httpx.MockTransport 造 429 / 500,全程不碰网络(conftest 已全局禁网)。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable

import httpx
import pytest
from mainspring.agent import Agent
from mainspring.errors import (
    DEGRADABLE_ERROR_TYPES,
    ERROR_CLASSIFICATION,
    RETRYABLE_ERROR_TYPES,
    ModelAPIError,
)
from mainspring.model import (
    ChatModel,
    ConcurrencyLimitedModel,
    ModelProfile,
    ModelSettings,
    Provider,
    RetryPolicy,
    StreamEvent,
    call_with_retry,
)
from mainspring.providers._openai_compat import OpenAICompatibleModel
from mainspring.runner import RunConfig, Runner
from mainspring.testing import RecordingModel, new_fixture
from mainspring.types import Message, ModelResponse, RunEvent, ToolSpec, Usage
from pydantic import SecretStr

Handler = Callable[[httpx.Request], httpx.Response]
BASE_URL = "https://api.example.com/v1"


class ListSink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, event_type: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == event_type]


def _openai_model(
    handler: Handler, *, settings: ModelSettings | None = None
) -> OpenAICompatibleModel:
    return OpenAICompatibleModel(
        profile=ModelProfile(model="test-model", context_window=8192, supports_tools=True),
        provider=Provider(name="openai", base_url=BASE_URL, api_key=SecretStr("sk-test")),
        settings=settings,
        transport=httpx.MockTransport(handler),
    )


def _fast_retry(max_attempts: int = 3, initial_backoff: float = 0.001) -> ModelSettings:
    """重试设置:退避压到毫秒级,用例不必真的等 1 秒、3 秒。"""
    return ModelSettings(
        retry=RetryPolicy(max_attempts=max_attempts, initial_backoff=initial_backoff)
    )


def _ok_response() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": "好了"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        },
    )


def _rate_limited() -> httpx.Response:
    return httpx.Response(429, json={"error": {"message": "rate limited"}})


# --------------------------------------------------------------- 错误分类表


def test_error_classification_table_is_consistent() -> None:
    # 可重试集合由分类表派生,不再手工维护两份
    assert {"rate_limit", "server_error", "timeout"} == RETRYABLE_ERROR_TYPES
    # 可降级集合:换一家可能就好了(含鉴权失败——换 key 或换厂商是同一类处置)
    assert {
        "rate_limit",
        "server_error",
        "timeout",
        "auth_error",
        "invalid_response",
        "unknown",
    } == DEGRADABLE_ERROR_TYPES
    # 表里每一项都要与 ModelAPIError 的缺省推导一致,否则分类表形同虚设
    for label, error_class in ERROR_CLASSIFICATION.items():
        assert ModelAPIError("x", error_type=label).retryable is error_class.retryable
        assert error_class.description


def test_request_level_errors_are_neither_retried_nor_degraded() -> None:
    """400/内容拦截:重试是浪费,换厂商也是同一个错——直接上抛才诚实。"""
    for label in ("invalid_request", "content_filter"):
        error_class = ERROR_CLASSIFICATION[label]
        assert error_class.retryable is False and error_class.degrade is False


# ------------------------------------------------------------ 退避与耗尽


async def test_rate_limit_backoff_sequence_grows_exponentially() -> None:
    attempts = {"n": 0}
    delays: list[float] = []

    async def flaky() -> str:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise ModelAPIError("429", error_type="rate_limit", status_code=429)
        return "ok"

    async def pause(delay: float) -> None:
        delays.append(delay)

    policy = RetryPolicy(max_attempts=3, initial_backoff=1.0, max_backoff=30.0)
    result, total = await call_with_retry(flaky, policy, sleep=pause)

    assert (result, total) == ("ok", 3)
    assert len(delays) == 2
    # 第 1 次退避 1.0 乘 [0.5,1.5)、第 2 次退避 2.0 乘 [0.5,1.5):区间不重叠,指数增长可验
    assert 0.5 <= delays[0] < 1.5
    assert 1.0 <= delays[1] < 3.0


async def test_backoff_is_capped_by_max_backoff() -> None:
    """指数退避必须被 max_backoff 封顶,否则连续 429 下等待时间会无界膨胀。"""
    delays: list[float] = []

    async def always_429() -> str:
        raise ModelAPIError("429", error_type="rate_limit")

    async def pause(delay: float) -> None:
        delays.append(delay)

    policy = RetryPolicy(max_attempts=4, initial_backoff=1.0, max_backoff=1.2)
    with pytest.raises(ModelAPIError):
        await call_with_retry(always_429, policy, sleep=pause)

    assert len(delays) == 3
    assert all(0 < delay <= 1.2 for delay in delays)


async def test_retry_exhaustion_becomes_non_retryable() -> None:
    """重试耗尽后错误必须转成不可重试:本层手段用尽,继续抛 retryable 只会让
    上层(FallbackModel / 降级路径)再来一轮注定失败的退避。原错误语义原样保留。
    """

    async def always_429() -> str:
        raise ModelAPIError(
            "429", provider="openai", model="gpt-x", error_type="rate_limit", status_code=429
        )

    async def pause(_: float) -> None:
        return None

    with pytest.raises(ModelAPIError) as excinfo:
        await call_with_retry(
            always_429, RetryPolicy(max_attempts=2, initial_backoff=0), sleep=pause
        )

    error = excinfo.value
    assert error.retryable is False  # 这一层手段用尽,上层该换模型而不是继续退避
    assert error.error_type == "rate_limit"  # 分类与状态码原样保留
    assert error.status_code == 429
    assert (error.provider, error.model) == ("openai", "gpt-x")
    assert "已尝试 2 次" in error.message


async def test_non_retryable_and_whitelist_errors_pass_through_untouched() -> None:
    """两个分支:不可重试错误不进重试循环;白名单为空时连可重试类型也直接穿透。

    共同点是「重试层对错误透明」——不该重试的调用次数必须为 1,错误语义不被改写。
    """
    attempts = {"n": 0}

    async def auth_failure() -> str:
        attempts["n"] += 1
        raise ModelAPIError("401", error_type="auth_error", status_code=401)

    with pytest.raises(ModelAPIError) as excinfo:
        await call_with_retry(auth_failure, RetryPolicy(max_attempts=3))
    assert attempts["n"] == 1  # 鉴权失败不重试
    assert excinfo.value.retryable is False

    async def timeout_not_in_whitelist() -> str:
        raise ModelAPIError("timeout", error_type="timeout")

    with pytest.raises(ModelAPIError) as excinfo2:
        await call_with_retry(timeout_not_in_whitelist, RetryPolicy(max_attempts=3, retry_on=()))
    assert excinfo2.value.error_type == "timeout"


# ------------------------------------------------------- 重试可见(端到端)


async def test_llm_call_reports_attempts_after_retry() -> None:
    """429 两次后成功:事件里的 attempts 必须是 3,而不是恒为 1。"""
    seen = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["n"] += 1
        return _rate_limited() if seen["n"] < 3 else _ok_response()

    model = _openai_model(handler, settings=_fast_retry())
    sink = ListSink()
    agent = Agent(name="demo", instructions="", model=model, tools=[])

    result = await Runner(sink=sink).run(agent, "hi", cfg=RunConfig(max_turns=1))

    assert result.finish_reason == "stop"
    assert seen["n"] == 3
    assert sink.of_type("llm_call")[0].payload["attempts"] == 3
    assert result.usage.input_tokens == 3  # 只计成功那次的用量,重试不重复记账


async def test_llm_call_reports_single_attempt_without_retry() -> None:
    """对照组:无重试时 attempts 恒为 1,防止字段被实现写死成假数据。"""
    model = _openai_model(lambda request: _ok_response(), settings=_fast_retry())
    sink = ListSink()
    agent = Agent(name="demo", instructions="", model=model, tools=[])

    await Runner(sink=sink).run(agent, "hi", cfg=RunConfig(max_turns=1))

    assert sink.of_type("llm_call")[0].payload["attempts"] == 1


async def test_run_fails_with_non_retryable_error_after_exhaustion() -> None:
    """端到端:重试耗尽后 run 以 run_failed 收场且错误不可重试——Runner 不再自作主张重试。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return _rate_limited()

    model = _openai_model(handler, settings=_fast_retry(max_attempts=2))
    sink = ListSink()
    agent = Agent(name="demo", instructions="", model=model, tools=[])

    with pytest.raises(ModelAPIError) as excinfo:
        await Runner(sink=sink).run(agent, "hi", cfg=RunConfig(max_turns=1))

    assert excinfo.value.retryable is False
    assert sink.of_type("run_failed")[0].payload["exception_type"] == "ModelAPIError"


async def test_stream_retries_once_before_first_token() -> None:
    """流式不做退避重试(T3-5 细化):首帧前断流只重来一次,封顶两次。"""
    seen = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["n"] += 1
        return _rate_limited()

    model = _openai_model(handler, settings=_fast_retry())

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in model.stream([Message(role="user", content="x")], [], _fast_retry()):
            pass

    assert seen["n"] == 2  # 首次 + 一次重试,不按 RetryPolicy 的 max_attempts 退避
    assert excinfo.value.error_type == "rate_limit" and excinfo.value.retryable is True


# ------------------------------------------------------------- 并发限流


class SlowModel(ChatModel):
    """计时模型:并发调用落在 sleep 里,便于观察同时在途的数量。"""

    __test__ = False

    def __init__(self, delay: float = 0.01) -> None:
        super().__init__(
            profile=ModelProfile(model="slow", context_window=8192, supports_tools=True),
            provider=Provider(name="test"),
        )
        self.delay = delay
        self.calls = 0

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        self.calls += 1
        await asyncio.sleep(self.delay)
        return ModelResponse(
            message=Message(role="assistant", content="ok"),
            usage=Usage(),
            finish_reason="stop",
        )

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        self.calls += 1
        await asyncio.sleep(self.delay)
        yield StreamEvent(type="text", text="ok")
        yield StreamEvent(type="finish", finish_reason="stop")


async def test_concurrency_limiter_caps_in_flight_calls() -> None:
    inner = SlowModel()
    limited = ConcurrencyLimitedModel(inner, limit=2)
    messages = [Message(role="user", content="hi")]

    await asyncio.gather(*(limited.chat(messages, [], ModelSettings()) for _ in range(6)))

    assert inner.calls == 6
    assert limited.limit == 2
    assert limited.peak == 2  # 观察口:真的限住了,不是「理论上限流」
    assert limited.in_flight == 0  # 全部释放


async def test_concurrency_limiter_caps_streams_too() -> None:
    limited = ConcurrencyLimitedModel(SlowModel(), limit=1)

    async def consume() -> None:
        async for _ in limited.stream([Message(role="user", content="hi")], [], ModelSettings()):
            pass

    await asyncio.gather(*(consume() for _ in range(3)))

    assert limited.peak == 1  # 流式也在闸门内


def test_concurrency_limiter_passes_through_profile_and_settings() -> None:
    inner = SlowModel(delay=0)
    limited = ConcurrencyLimitedModel(inner, limit=3)

    assert (limited.profile, limited.provider, limited.settings) == (
        inner.profile,
        inner.provider,
        inner.settings,
    )
    assert isinstance(limited, ChatModel)  # 自身即 ChatModel:可任意嵌套


def test_concurrency_limiter_rejects_invalid_limit() -> None:
    """limit=0 会让信号量形同虚设(所有调用永久阻塞),必须在构造期拒绝。"""
    with pytest.raises(ValueError, match="limit 必须"):
        ConcurrencyLimitedModel(SlowModel(), limit=0)


async def test_concurrency_limiter_composes_with_other_wrappers() -> None:
    """与另一个包装器叠加:限流在内、录制在外,两者都不知道对方的存在。"""
    fixture = new_fixture(provider="test", model="test-model", case="compose")
    model = RecordingModel(ConcurrencyLimitedModel(SlowModel(delay=0), limit=1), fixture)
    messages = [Message(role="user", content="你好")]

    response = await model.chat(messages, [], ModelSettings())
    await asyncio.gather(*(model.chat(messages, [], ModelSettings()) for _ in range(3)))

    assert response.message.text_content() == "ok"
    assert len(fixture.interactions) == 4  # 外层的每一次调用都被录下来
    assert model.inner.peak == 1  # 内层限流照旧生效
