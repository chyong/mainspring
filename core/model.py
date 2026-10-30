"""模型层:ChatModel 抽象 + ModelSettings + Provider/ModelProfile + 聚合器 + TestModel。

T1-2 落地(§2.3 / §2.8 / §2.11;六轮终审归属调整):

    ChatModel      chat / stream 双入口 + profile / provider 挂载
    ModelSettings  单次调用可调项全集(方言专有参数走 Provider.extra,不进本表)
    RetryPolicy    可重试标签白名单 + 指数退避 + 抖动;call_with_retry 为执行器
    Provider       鉴权与端点来源(api_key 为 SecretStr,序列化自动掩码)
    ModelProfile   能力标志(降级与压缩的公共分母)
    StreamEvent    provider 层流式增量;StreamAggregator 聚合为 ModelResponse
    TestModel      最小脚本化模型,支撑后续全部单测(CI 零 API 调用)

异常层级单点收口在 core/errors.py(ADR-012)。
"""

from __future__ import annotations

import asyncio
import random
import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, SecretStr

from .errors import AgentRunError, ModelAPIError
from .types import Message, ModelFinishReason, ModelResponse, ToolCall, ToolSpec, Usage

__all__ = [
    "ChatModel",
    "ConcurrencyLimitedModel",
    "ModelCall",
    "ModelProfile",
    "ModelSettings",
    "Provider",
    "RetryPolicy",
    "StreamAggregator",
    "StreamEvent",
    "TestModel",
    "ToolCallDelta",
    "call_with_retry",
]

T = TypeVar("T")


class RetryPolicy(BaseModel):
    """重试策略(§2.3)。"""

    max_attempts: int = 3
    initial_backoff: float = 1.0  # 秒,指数退避 + 抖动
    max_backoff: float = 30.0  # 退避上限:timeout=120s 级调用重试无 cap 会拖到 6 分钟+
    retry_on: tuple[str, ...] = ("rate_limit", "server_error", "timeout")


class ModelSettings(BaseModel):
    """单次调用可调项全集(§2.3)。

    方言专有参数(top_k / num_ctx / Bedrock region 等)走 Provider.extra,不进本表——
    ModelSettings 只收跨厂商公共分母。
    """

    temperature: float | None = None
    top_p: float | None = None
    max_output_tokens: int | None = None  # 优先级:settings > Profile > 端默认
    stop: list[str] = []
    timeout: float = 120.0  # 单次调用墙钟
    retry: RetryPolicy = RetryPolicy()
    extra_headers: dict[str, str] = {}
    reasoning_effort: Literal["minimal", "low", "medium", "high"] | None = None
    cache_hint: bool = True
    response_format: dict[str, Any] | None = None
    tool_choice: Literal["auto", "none", "required"] | str | None = None
    parallel_tool_calls: bool | None = None
    seed: int | None = None


class Provider(BaseModel):
    """鉴权与端点来源(§2.11;归 model.py,六轮终审自 providers/base.py 前移)。

    api_key 为 SecretStr:序列化自动掩码;密钥只经环境变量进入,永不进事件 / trace。
    extra 为方言逃逸口(Bedrock region / Vertex project / 端点专有参数)。
    """

    name: str
    base_url: str | None = None
    api_key: SecretStr | None = None
    api_version: str | None = None
    extra: dict[str, Any] = {}


class ModelProfile(BaseModel):
    """模型能力画像(§2.8):能力标志驱动降级,不靠运行时撞错。"""

    model: str
    context_window: int
    max_output_tokens: int | None = None
    supports_tools: bool = False
    supports_parallel_tool_calls: bool = False
    supports_json: Literal["json_schema", "json_object"] | None = None
    supports_reasoning: bool = False
    supports_prompt_cache: bool = False
    supports_vision: bool = False


class ToolCallDelta(BaseModel):
    """流式工具调用分片(按 index 聚合)。"""

    index: int = 0
    id: str | None = None
    name: str | None = None
    arguments: str | None = None


class StreamEvent(BaseModel):
    """provider 层流式增量(§2.11 辅助类型;T3-5 细化)。

    与运行层 RunEvent 是两层:ChatModel.stream 产 StreamEvent,Runner 组装为 RunEvent。
    `signature` 承载 Anthropic 的 signature_delta(T3-1):思考文本与签名在流式里是两个
    独立分片,聚合器要把签名补回 Message.thinking_signature,否则工具链后续轮回传会失败。
    """

    type: Literal["text", "thinking", "tool_call", "usage", "finish"]
    text: str | None = None
    thinking: str | None = None
    signature: str | None = None
    tool_call: ToolCallDelta | None = None
    usage: Usage | None = None
    finish_reason: ModelFinishReason | None = None


class ChatModel(ABC):
    """模型层契约(§2.11):chat / stream 双入口 + profile / provider 挂载。"""

    profile: ModelProfile
    provider: Provider
    settings: ModelSettings

    def __init__(
        self,
        *,
        profile: ModelProfile,
        provider: Provider,
        settings: ModelSettings | None = None,
    ) -> None:
        self.profile = profile
        self.provider = provider
        self.settings = settings or ModelSettings()

    @abstractmethod
    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse: ...

    @abstractmethod
    def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]: ...


class _ToolCallBuilder:
    def __init__(self) -> None:
        self.id = ""
        self.name = ""
        self.arguments = ""

    def apply(self, delta: ToolCallDelta) -> None:
        if delta.id:
            self.id = delta.id
        if delta.name:
            self.name += delta.name
        if delta.arguments:
            self.arguments += delta.arguments


class StreamAggregator:
    """把 provider 流式增量聚合为完整 ModelResponse(1.4 SSE 边界 / 2.4)。

    容忍空 choices 帧(仅 usage)、finish_reason 中间帧为 null(以末帧为准)。
    末帧完全缺失时按聚合结果推断(§2.4「以聚合结果为准」):有工具调用即
    tool_calls,否则 stop——否则兼容端点省略 finish 帧时工具会被静默丢弃。
    """

    def __init__(self) -> None:
        self._text = ""
        self._thinking = ""
        self._signature: str | None = None
        self._calls: dict[int, _ToolCallBuilder] = {}
        self._usage = Usage()
        self._finish: ModelFinishReason | None = None

    def feed(self, event: StreamEvent) -> None:
        if event.type == "text" and event.text:
            self._text += event.text
        elif event.type == "thinking":
            if event.thinking:
                self._thinking += event.thinking
            if event.signature:
                self._signature = event.signature
        elif event.type == "tool_call" and event.tool_call is not None:
            self._calls.setdefault(event.tool_call.index, _ToolCallBuilder()).apply(event.tool_call)
        elif event.type == "usage" and event.usage is not None:
            # 累加而非覆盖:Anthropic 把输入用量放在 message_start、输出用量放在
            # message_delta,分帧携带不同字段;单帧厂商(OpenAI 兼容)累加等价于赋值。
            self._usage = self._usage.merge(event.usage)
        elif event.type == "finish" and event.finish_reason is not None:
            self._finish = event.finish_reason

    def result(self) -> ModelResponse:
        calls = [
            ToolCall(
                # 兼容端点 / 分片缺失 id 时补生成,保证非空唯一(§2.7 四轮复审补)
                id=builder.id or f"call_{uuid.uuid4().hex}",
                name=builder.name,
                arguments=builder.arguments,
            )
            for _, builder in sorted(self._calls.items())
        ]
        message = Message(
            role="assistant",
            content=self._text,
            thinking=self._thinking or None,
            thinking_signature=self._signature,
            tool_calls=calls,
        )
        return ModelResponse(
            message=message, usage=self._usage, finish_reason=self._resolved_finish(calls)
        )

    def _resolved_finish(self, calls: list[ToolCall]) -> ModelFinishReason:
        """末帧缺失时按聚合结果推断;收到末帧则以末帧为准。"""
        if self._finish is not None:
            return self._finish
        return "tool_calls" if calls else "stop"


async def call_with_retry(
    operation: Callable[[], Awaitable[T]],
    policy: RetryPolicy,
    *,
    sleep: Callable[[float], Awaitable[None]] | None = None,
) -> tuple[T, int]:
    """按 RetryPolicy 执行一次操作,返回 (结果, 总尝试数)。

    仅重试 ModelAPIError 且 .retryable 为真、error_type 在 policy.retry_on 白名单内的错误;
    退避 = min(max_backoff, initial_backoff * 2^(attempt-1)) * 抖动。

    重试耗尽时抛**新的** ModelAPIError 且 `retryable=False`:这一层已经用尽手段,
    上层(FallbackModel)该做的不是再退避,而是换模型——错误类型 / 状态码 / provider
    原样保留,只是把「还能重试」这一项关掉。
    """
    pause = sleep or asyncio.sleep
    attempt = 0
    while True:
        attempt += 1
        try:
            return await operation(), attempt
        except ModelAPIError as exc:
            if not exc.retryable or exc.error_type not in policy.retry_on:
                raise
            if attempt >= policy.max_attempts:
                raise _exhausted_error(exc, attempt) from exc
            raw = policy.initial_backoff * (2 ** (attempt - 1))
            delay = min(policy.max_backoff, raw * random.uniform(0.5, 1.5))
            await pause(delay)


def _exhausted_error(exc: ModelAPIError, attempts: int) -> ModelAPIError:
    """重试耗尽的收口错误:保留原始分类与状态码,只把 retryable 置假。"""
    return ModelAPIError(
        f"{exc.message}(已尝试 {attempts} 次,停止重试)",
        provider=exc.provider,
        model=exc.model,
        status_code=exc.status_code,
        error_type=exc.error_type,
        retryable=False,
    )


@dataclass
class ModelCall:
    """TestModel 记录的一次调用,便于断言消息 / 工具 / 设置。"""

    messages: list[Message]
    tools: list[ToolSpec]
    settings: ModelSettings = field(default_factory=ModelSettings)


class TestModel(ChatModel):
    """脚本化模型(CI 主力,零网络):按顺序回放,字符串自动包成助手消息。

    responses 里可以是 ModelResponse / str / Exception(第 N 次调用抛出,用于异常路径)。
    脚本耗尽抛 AgentRunError——**故意不返回默认回答**:少写一条脚本和「用例其实没跑到底」
    长得一模一样,静默兜底会把这类错误藏起来。

    T2-8 完善:`add` 运行中追加脚本、`call_count` / `last_call` 断言便利属性、
    `assert_exhausted` 锁住「脚本必须全部用完」。
    """

    # pytest 按 Test* 前缀收集类,本类非测试类(仅命名),显式退出收集
    __test__ = False

    def __init__(
        self,
        responses: list[ModelResponse | str | Exception] | None = None,
        *,
        profile: ModelProfile | None = None,
        provider: Provider | None = None,
        settings: ModelSettings | None = None,
    ) -> None:
        super().__init__(
            profile=profile
            or ModelProfile(
                model="test-model",
                context_window=32000,
                supports_tools=True,
                supports_parallel_tool_calls=True,
                supports_json="json_schema",
                supports_reasoning=True,
            ),
            provider=provider or Provider(name="test"),
            settings=settings,
        )
        self._responses = list(responses or [])
        self._cursor = 0
        self.calls: list[ModelCall] = []

    def add(self, *items: ModelResponse | str | Exception) -> None:
        """追加脚本(多步场景里前一步结果决定后一步怎么答时用)。"""
        self._responses.extend(items)

    @property
    def call_count(self) -> int:
        return len(self.calls)

    @property
    def remaining(self) -> int:
        """未消耗的脚本条数。"""
        return len(self._responses) - self._cursor

    @property
    def last_call(self) -> ModelCall:
        """最近一次调用(断言模型看到了什么);尚无调用即报错。"""
        if not self.calls:
            raise AgentRunError("TestModel 尚未被调用")
        return self.calls[-1]

    def assert_exhausted(self) -> None:
        """脚本必须全部用完:剩下条目说明用例少跑了步骤,断言其实没验到。"""
        if self.remaining:
            raise AssertionError(
                f"TestModel 还剩 {self.remaining} 条脚本未使用:用例可能提前结束,断言范围被缩小"
            )

    def _next(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        self.calls.append(ModelCall(messages=list(messages), tools=list(tools), settings=settings))
        if self._cursor >= len(self._responses):
            raise AgentRunError("TestModel 脚本已耗尽:请补充 responses")
        item = self._responses[self._cursor]
        self._cursor += 1
        if isinstance(item, Exception):
            raise item
        if isinstance(item, str):
            return ModelResponse(
                message=Message(role="assistant", content=item),
                usage=Usage(),
                finish_reason="stop",
            )
        return item

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        return self._next(messages, tools, settings)

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        response = self._next(messages, tools, settings)
        # 规范序(§2.1):thinking → text → tool_calls,与真实 provider 的推送顺序一致
        if response.message.thinking:
            yield StreamEvent(type="thinking", thinking=response.message.thinking)
        if response.message.thinking_signature:
            yield StreamEvent(type="thinking", signature=response.message.thinking_signature)
        text = response.message.text_content()
        for chunk in _chunk_text(text):
            yield StreamEvent(type="text", text=chunk)
        for index, call in enumerate(response.message.tool_calls):
            yield StreamEvent(
                type="tool_call",
                tool_call=ToolCallDelta(
                    index=index, id=call.id, name=call.name, arguments=call.arguments
                ),
            )
        yield StreamEvent(type="usage", usage=response.usage)
        yield StreamEvent(type="finish", finish_reason=response.finish_reason)


def _chunk_text(text: str, size: int = 4) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


class ConcurrencyLimitedModel(ChatModel):
    """并发限流包装器(T2-9):同一模型同时在途调用不超过 limit。

    组合优于继承——它自己就是 ChatModel,profile / provider / settings 全部透传,因此可以和
    任意模型包装器(FallbackModel、录制回放、重试装饰器)按任意顺序嵌套,限流层不必知道
    内层是谁;peak / in_flight 是观测口,让「真的限住了」可以被断言,而不是靠读代码相信。
    """

    def __init__(self, inner: ChatModel, *, limit: int = 4) -> None:
        if limit < 1:
            raise ValueError(f"limit 必须 >= 1,收到 {limit}")
        super().__init__(profile=inner.profile, provider=inner.provider, settings=inner.settings)
        self.inner = inner
        self.limit = limit
        self._semaphore = asyncio.Semaphore(limit)
        self._in_flight = 0
        self.peak = 0

    @property
    def in_flight(self) -> int:
        """当前在途调用数(观测用)。"""
        return self._in_flight

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        async with self._slot():
            return await self.inner.chat(messages, tools, settings)

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        async with self._slot():
            async for event in self.inner.stream(messages, tools, settings):
                yield event

    @asynccontextmanager
    async def _slot(self) -> AsyncIterator[None]:
        async with self._semaphore:
            self._in_flight += 1
            self.peak = max(self.peak, self._in_flight)
            try:
                yield
            finally:
                self._in_flight -= 1
