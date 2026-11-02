"""模型层:Runner 与真实 LLM 端点之间的唯一边界。

数据流:上层(Runner / Agent)持有 ChatModel,经 chat(一次性)或 stream(逐帧)调用;
方言适配在 core/providers/,本模块只定契约与公共机制——重试(call_with_retry)、
断流重试(stream_single_retry)、流式聚合(StreamAggregator)、多模型降级(FallbackModel)
与零网络测试替身(TestModel)。实现方必须把一切失败映射为 ModelAPIError 并带上
error_type / retryable(分类表见 core/errors.py):上层对错误的一切处置都靠这两个字段。

两级容错各管一段,不要越界:call_with_retry 在单模型内按 RetryPolicy 退避,耗尽后把
retryable 置 False 上抛;FallbackModel 据此换模型,自己不再退避。流式另有硬约束:内容
帧一旦推出就无法撤回,故断流重试与流式降级都只允许发生在首帧之前。

T1-2 落地(§2.3 / §2.8 / §2.11;六轮终审归属调整):

    ChatModel      chat / stream 双入口 + profile / provider 挂载
    ModelSettings  单次调用可调项全集(方言专有参数走 Provider.extra,不进本表)
    RetryPolicy    可重试标签白名单 + 指数退避 + 抖动;call_with_retry 为执行器
    Provider       鉴权与端点来源(api_key 为 SecretStr,序列化自动掩码)
    ModelProfile   能力标志(降级与压缩的公共分母)
    StreamEvent    provider 层流式增量;StreamAggregator 聚合为 ModelResponse
    TestModel      最小脚本化模型,支撑后续全部单测(CI 零 API 调用)

ToolSpec / ToolCall / ToolResult 整组归 types.py:ChatModel 签名引用它们、tool.py 又引
RetryPolicy,留在这里会构成 model.py ↔ tool.py 环(六轮终审)。
异常层级单点收口在 core/errors.py(ADR-012)。
"""

from __future__ import annotations

import asyncio
import random
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar, cast

from pydantic import BaseModel, SecretStr

from .errors import DEGRADABLE_ERROR_TYPES, AgentRunError, ModelAPIError
from .types import Message, ModelFinishReason, ModelResponse, ToolCall, ToolSpec, Usage

__all__ = [
    "ChatModel",
    "ConcurrencyLimitedModel",
    "FallbackEvent",
    "FallbackModel",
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
    "drain_fallbacks",
    "stream_single_retry",
]

T = TypeVar("T")


class RetryPolicy(BaseModel):
    """重试策略(§2.3):error_type 白名单 + 指数退避 + 抖动。

    retry_on 按 ModelAPIError.error_type 过滤(默认三项与 errors.RETRYABLE_ERROR_TYPES
    同源,均由 T2-9 分类表派生),而不是按异常类型判断——非 ModelAPIError 一律不重试。
    max_attempts 是**总**尝试次数(含首次);退避公式见 call_with_retry,tool.py 的工具
    重试复用本模型与同一公式。
    """

    max_attempts: int = 3
    initial_backoff: float = 1.0  # 秒,指数退避 + 抖动
    max_backoff: float = 30.0  # 退避上限:timeout=120s 级调用重试无 cap 会拖到 6 分钟+
    retry_on: tuple[str, ...] = ("rate_limit", "server_error", "timeout")


class ModelSettings(BaseModel):
    """单次调用可调项全集(§2.3)。

    方言专有参数(top_k / num_ctx / Bedrock region 等)走 Provider.extra,不进本表——
    ModelSettings 只收跨厂商公共分母。timeout / retry 是调用编排而非采样参数,也在本表:
    每次调用自带完整的墙钟与退避策略,provider 层无需再向外找配置。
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
    # 思考内容是否回传后续轮(T3-9)。默认关:主流端点(o 系 / deepseek-reasoner)不接受
    # 入站 reasoning,回传轻则被忽略、重则 400,而思考原文对后续轮几乎没有增量信息。
    # 打开后 OpenAI 兼容层把 Message.thinking 作为 reasoning_content 下发,给自建 vLLM 一类
    # 需要「思考透传」的端点用。Anthropic / Gemini 不受本开关影响——它们的工具链协议
    # 强制要求回传带签名的思考块,那是正确性前提,不是优化项。
    replay_thinking: bool = False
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
    """模型能力画像(§2.8):能力标志驱动降级,不靠运行时撞错。

    消费方:providers.base 的 apply_profile / check_message_capabilities 以此做调用前
    守卫(硬需求缺报错、软需求降级告警),context_window 供 Runner 的上下文压缩定窗口,
    supports_json 决定 output.py 结构化输出走哪条路径。默认全关是保守原则:错开能力
    的代价是撞 provider 500,多关一个的代价只是少一项优化。
    """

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
    """流式工具调用分片;聚合器按 index 归组,同组 name / arguments 为增量拼接。

    id 例外:非空即覆盖而非拼接(部分端点会在首帧之后重复补发完整 id)。
    """

    index: int = 0
    id: str | None = None
    name: str | None = None
    arguments: str | None = None


class StreamEvent(BaseModel):
    """provider 层流式增量(§2.11 辅助类型;T3-5 细化)。

    与运行层 RunEvent 是两层:ChatModel.stream 产 StreamEvent,Runner 组装为 RunEvent。
    `signature` 承载 Anthropic 的 signature_delta(T3-1):思考文本与签名在流式里是两个
    独立分片,聚合器要把签名补回 Message.thinking_signature,否则工具链后续轮回传会失败。
    `attempts` 只落在 `finish` 帧上(T3-5):断流重试过一次就要如实上报,否则 llm_call
    会声称「一次就成功」,把重试成本藏起来。
    """

    type: Literal["text", "thinking", "tool_call", "usage", "finish"]
    text: str | None = None
    thinking: str | None = None
    signature: str | None = None
    tool_call: ToolCallDelta | None = None
    usage: Usage | None = None
    finish_reason: ModelFinishReason | None = None
    attempts: int | None = None


class ChatModel(ABC):
    """模型层契约(§2.11):chat / stream 双入口 + profile / provider 挂载。

    实现方职责:两个入口收到的 settings 是本次调用的权威配置(retry / timeout 亦随调用
    传入,见 _openai_compat 的编排);失败必须收敛为 ModelAPIError,不得裸抛 httpx / SDK
    异常——否则重试与降级两层判据全部失效。profile / provider 与实现正交,换端点换厂商
    不动实现类(工厂与能力守卫见 providers/base.py)。
    """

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
    """单个工具调用的分片累积器(按 index 归组,拼接语义见 ToolCallDelta)。"""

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
        self._attempts = 1  # 断流重试后由 finish 帧改写(默认一次就成)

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
        elif event.type == "finish":
            if event.finish_reason is not None:
                self._finish = event.finish_reason
            if event.attempts is not None:
                self._attempts = event.attempts

    def result(self) -> ModelResponse:
        """组装最终响应;工具调用按 index 升序(分片乱序到达仍还原模型声明序)。"""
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
            message=message,
            usage=self._usage,
            finish_reason=self._resolved_finish(calls),
            attempts=self._attempts,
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
    """按 RetryPolicy 执行 operation,返回 (结果, 总尝试数)。

    重试判据三条同时满足才退避重来:ModelAPIError 实例、.retryable 为真、error_type 在
    policy.retry_on 白名单内;其余错误原样上抛。退避 = min(max_backoff,
    initial_backoff * 2^(attempt-1)) * 抖动(0.5~1.5,防同批调用同刻重发);
    `sleep` 参数供测试注入假时钟,免得单测真的睡在退避上。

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


# 一旦推出就无法撤回的增量:出现过这些帧,断流就不能重来(会接出两段拼接的答案)
_UNRECALLABLE_EVENT_TYPES = frozenset({"text", "thinking", "tool_call"})
_MAX_STREAM_ATTEMPTS = 2  # 首次 + 一次重试


async def stream_single_retry(
    open_stream: Callable[[], AsyncIterator[StreamEvent]],
) -> AsyncIterator[StreamEvent]:
    """SSE 断流在**单次调用**内重试一次(T3-5 / ADR-003 边界)。

    两条判据缺一不可:

    1. **一帧内容都还没向外推**:已推出去的半个回答撤不回来,重来只会让调用方看到两段
       拼接的答案(usage / finish 这类元数据帧算「尚未推出内容」,它们撤回无害);
    2. **错误可重试**(`ModelAPIError.retryable`):网络抖动 / 5xx / 超时值得重来,
       401 / 400 再来一次还是同一个结果。

    重试固定 1 次且立即重来(不按 RetryPolicy 退避):流已经开着,长退避只是把客户端晾在
    那儿;也**不跨步重试**——跨步是 Runner 的循环语义,模型层不替它决定再花一步。

    重试次数落在 `finish` 帧的 `attempts` 上,聚合器据此回填 `ModelResponse.attempts`,
    免得 llm_call 声称「一次就成功」把重试成本藏掉。
    """
    attempts = 0
    while True:
        attempts += 1
        pushed = False
        try:
            async for event in open_stream():
                if event.type in _UNRECALLABLE_EVENT_TYPES:
                    pushed = True
                if event.type == "finish":
                    yield event.model_copy(update={"attempts": attempts})
                else:
                    yield event
            return
        except ModelAPIError as exc:
            if pushed or attempts >= _MAX_STREAM_ATTEMPTS or not exc.retryable:
                raise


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
    """把文本切成固定长度小块,模拟真实 provider 的流式分片;空文本也返回一个空块。"""
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


class ConcurrencyLimitedModel(ChatModel):
    """并发限流包装器(T2-9):同一模型同时在途调用不超过 limit。

    组合优于继承——它自己就是 ChatModel,profile / provider / settings 全部透传,因此可以和
    任意模型包装器(FallbackModel、录制回放、重试装饰器)按任意顺序嵌套,限流层不必知道
    内层是谁;peak / in_flight 是观测口,让「真的限住了」可以被断言,而不是靠读代码相信。

    并发约束:槽位自获取起持有到 chat 返回 / stream 耗尽(含异常与上游放弃消费),一条
    慢流会占住一个坑;计数在信号量临界区内更新,单事件循环内无竞态。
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


class FallbackEvent(BaseModel):
    """一次降级记录(§2.4 `model_fallback` 事件的模型层来源,T3-3)。

    降级事实发生在模型层,事件落点只能在 Runner——所以模型层先记账,Runner 在调用返回后
    `drain_fallbacks()` 取走并补上 run_id / step_id 发成 RunEvent(provider 层不产 RunEvent
    的分层不变)。`reason` 区分「失败后降级」与「冷却窗口命中直接走备选」。
    """

    from_model: str
    to_model: str
    error_type: str
    reason: Literal["error", "cooldown"] = "error"


@dataclass
class _ChainEntry:
    """降级链上的一段:模型 + 冷却状态(失败次数与最后一次错误标签用于审计)。"""

    model: ChatModel
    cooldown_until: float = 0.0
    failures: int = 0
    last_error_type: str = "unknown"

    @property
    def name(self) -> str:
        return self.model.profile.model


class FallbackModel(ChatModel):
    """多模型容灾组合器(T3-3):错误分类 → 按序降级 → 冷却窗口。

    三条边界写死在实现里,而不是留给调用方「记得」:

    1. **只有值得降级的错误才降级**:判据是 `DEGRADABLE_ERROR_TYPES`(T2-9 分类表)。
       `invalid_request` 换一家也一样错,`content_filter` 换一家也被拦——这类错误原样上抛,
       否则只是把同一个 400 拿去别处再撞一次;
    2. **重试在降级之前**:内层模型自己的 `call_with_retry` 已经用尽退避,到这里说明该换模型了
       (`retryable=False`),这一层不再退避;
    3. **流式遵循 ADR-003 简化策略**:首字节前失败可降级,一旦开始向外推流就不再降级——
       半个回答接半个回答会污染上下文,不如让上层明确失败。

    失败的一段进入冷却窗口(`cooldown` 秒),窗口内后续调用直接跳过它但仍会记一条
    `reason="cooldown"` 的降级记录(审计要能回答「这次为什么没用主模型」);
    全部段都在冷却时按序照试(fail-open):宁可在冷却期试一次,也不硬失败。
    """

    def __init__(
        self,
        primary: ChatModel,
        *fallbacks: ChatModel,
        cooldown: float = 30.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not fallbacks:
            raise ValueError("FallbackModel 至少需要一个备选模型,否则它只是多余的一层包装")
        if cooldown < 0:
            raise ValueError(f"cooldown 不能为负,收到 {cooldown}")
        super().__init__(
            profile=primary.profile, provider=primary.provider, settings=primary.settings
        )
        self._entries = [_ChainEntry(primary), *(_ChainEntry(model) for model in fallbacks)]
        self.cooldown = cooldown
        self._clock = clock or time.monotonic
        self._pending: list[FallbackEvent] = []
        self.fallbacks_taken = 0  # 观测口:真正切走的次数(冷却跳过不计)

    # ------------------------------------------------------------------ 观测口

    @property
    def chain(self) -> list[str]:
        """降级链的模型标识(声明序)。"""
        return [entry.name for entry in self._entries]

    @property
    def failures(self) -> dict[str, int]:
        """各段累计失败次数(冷却判定之外的运维视图)。"""
        return {entry.name: entry.failures for entry in self._entries}

    @property
    def segments(self) -> tuple[ChatModel, ...]:
        """各段模型对象(声明序)。

        它是「穿透取记录」的公开入口:FallbackModel 有多个下游而不是单个 `.inner`,
        审计函数(降级 / 结构化重试)只能靠它走进去,否则套在里面的记录会被静默丢掉。
        """
        return tuple(entry.model for entry in self._entries)

    def cooldown_remaining(self, model: str) -> float:
        """指定模型还剩多少秒冷却(不在冷却返回 0)。"""
        remaining = 0.0
        for entry in self._entries:
            if entry.name == model:
                remaining = max(0.0, entry.cooldown_until - self._clock())
        return remaining

    def drain_fallbacks(self) -> list[FallbackEvent]:
        """取走并清空待上报的降级记录(Runner 每次调用后调用一次)。"""
        pending, self._pending = self._pending, []
        return pending

    # ------------------------------------------------------------------ 入口

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        """按序尝试降级链;段失败即记账换下一段,全部失败抛链上最后一个错误。"""
        candidates = self._candidates()
        error: ModelAPIError | None = None
        for index, entry in enumerate(candidates):
            try:
                response = await entry.model.chat(messages, tools, settings)
            except ModelAPIError as exc:
                self._handle_failure(entry, candidates, index, exc)
                error = exc
                continue
            self._mark_healthy(entry)
            return response
        raise error or AgentRunError("降级链为空:没有可尝试的模型")

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        """流式降级:先取首帧再对外产出,首帧后的失败一律上抛(ADR-003)。"""
        candidates = self._candidates()
        error: ModelAPIError | None = None
        for index, entry in enumerate(candidates):
            iterator = entry.model.stream(messages, tools, settings).__aiter__()
            try:
                first = await iterator.__anext__()
            except StopAsyncIteration:
                self._mark_healthy(entry)
                return
            except ModelAPIError as exc:
                self._handle_failure(entry, candidates, index, exc)
                error = exc
                continue
            # 首字节已产出:此后失败一律上抛,不再换模型(ADR-003)
            self._mark_healthy(entry)
            yield first
            async for event in iterator:
                yield event
            return
        raise error or AgentRunError("降级链为空:没有可尝试的模型")

    # ------------------------------------------------------------------ 内部

    def _candidates(self) -> list[_ChainEntry]:
        """按序给出可尝试的段;跳过冷却段并记一条 cooldown 降级记录。"""
        now = self._clock()
        live = [entry for entry in self._entries if entry.cooldown_until <= now]
        cooling = [entry for entry in self._entries if entry.cooldown_until > now]
        if not live:  # 全部冷却:fail-open,按序照试
            return list(self._entries)
        if cooling:
            self._record(cooling[0], live[0], cooling[0].last_error_type, "cooldown")
        return live

    def _handle_failure(
        self,
        entry: _ChainEntry,
        candidates: list[_ChainEntry],
        index: int,
        exc: ModelAPIError,
    ) -> None:
        if exc.error_type not in DEGRADABLE_ERROR_TYPES:
            raise exc  # 不值得降级:原样上抛,别把同一个错误拿去别处再撞
        entry.failures += 1
        entry.last_error_type = exc.error_type
        entry.cooldown_until = self._clock() + self.cooldown
        if index + 1 < len(candidates):
            self._record(entry, candidates[index + 1], exc.error_type, "error")

    def _mark_healthy(self, entry: _ChainEntry) -> None:
        """成功即清零冷却:冷却只为跳过持续故障的段,不该在恢复后继续生效。"""
        entry.cooldown_until = 0.0

    def _record(
        self, source: _ChainEntry, target: _ChainEntry, error_type: str, reason: str
    ) -> None:
        """记一条降级事件;reason="error" 计入 fallbacks_taken,冷却跳过不计。"""
        if reason == "error":
            self.fallbacks_taken += 1
        self._pending.append(
            FallbackEvent(
                from_model=source.name,
                to_model=target.name,
                error_type=error_type,
                reason=cast(Any, reason),
            )
        )


def drain_fallbacks(model: ChatModel) -> list[FallbackEvent]:
    """收集模型包装链上累积的降级记录(降级在模型层,事件由 Runner 落 trace)。

    沿包装链向内走:调用方常把限流 / 录制回放套在 FallbackModel 外面,降级记录在最里层,
    不穿透取就会被静默丢掉。`_walk_models` 同时走 `.inner`(单下游)与 `.segments`
    (FallbackModel 的多下游),因此 `FallbackModel(FallbackModel(a, b), c)` 这种嵌套也取得到。
    """
    records: list[FallbackEvent] = []
    for cursor in _walk_models(model):
        drain = getattr(cursor, "drain_fallbacks", None)
        if callable(drain):
            records.extend(drain())
    return records


def _walk_models(model: ChatModel) -> Iterator[ChatModel]:
    """广度优先遍历模型包装链,`seen` 防自引用(let 环形的包装死循环)。"""
    queue: list[ChatModel] = [model]
    seen: set[int] = set()
    while queue:
        cursor = queue.pop(0)
        if id(cursor) in seen:
            continue
        seen.add(id(cursor))
        yield cursor
        inner = getattr(cursor, "inner", None)
        if isinstance(inner, ChatModel):
            queue.append(inner)
        segments = getattr(cursor, "segments", ())
        if isinstance(segments, tuple):
            queue.extend(item for item in segments if isinstance(item, ChatModel))
